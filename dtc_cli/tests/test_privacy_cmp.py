import base64
import json
import re
import zlib
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from dtc_cli.cli import cli

from dtc_cli import cmp_erasure, privacy_backup

EMAIL = "synthetic@example.test"


def _signed(payload, compress):
    raw = json.dumps(payload).encode()
    if compress:
        head = "." + base64.urlsafe_b64encode(zlib.compress(raw)).decode().rstrip("=")
    else:
        head = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return head + ":1abcde:sig"


def test_session_decoder_handles_django_formats():
    assert cmp_erasure.decode_session_user(_signed({"_auth_user_id": "7"}, True)) == "7"
    assert cmp_erasure.decode_session_user(_signed({"_auth_user_id": "8"}, False)) == "8"
    legacy = base64.b64encode(b"hash:" + json.dumps({"_auth_user_id": "9"}).encode()).decode()
    assert cmp_erasure.decode_session_user(legacy) == "9"
    assert cmp_erasure.decode_session_user(_signed({"cart": 1}, True)) is None
    assert cmp_erasure.decode_session_user("not-a-session") is None


@pytest.mark.parametrize(
    ("text", "hit"),
    [
        ('["synthetic@example.test"]', True),
        ("Failed for Synthetic@Example.TEST.", True),
        ("synthetic@example.test", True),
        ("<synthetic@example.test>", True),
        ('["xsynthetic@example.test"]', False),
        ("synthetic@example.test.au", False),
        ("synthetic@example.tests", False),
        ("a.synthetic@example.test", False),
    ],
)
def test_mention_pattern_matches_whole_address_only(text, hit):
    # Postgres ARE and Python re agree on this subset; apply uses it with ~*.
    pattern = cmp_erasure.mention_pattern(EMAIL)
    assert bool(re.search(pattern, text, re.IGNORECASE)) is hit


def test_sql_embeds_inputs_only_as_hex_or_validated_tokens():
    tricky = "o'brien+x@example.test"
    sql = cmp_erasure.build_sql(cmp_erasure.SqlRequest(tricky, "plan", ("abcdef0123456789",)))
    assert "o'brien" not in sql and tricky.encode().hex() in sql
    with pytest.raises(cmp_erasure.CmpErasureError):
        cmp_erasure.build_sql(cmp_erasure.SqlRequest(EMAIL, "plan", ("x'); drop table y; --",)))
    with pytest.raises(cmp_erasure.CmpErasureError):
        cmp_erasure.build_sql(cmp_erasure.SqlRequest(EMAIL, "apply", expected_digest="nope"))
    with pytest.raises(cmp_erasure.CmpErasureError):
        cmp_erasure.build_sql(cmp_erasure.SqlRequest("not an email", "verify"))
    # Preview and verify never commit.
    for mode in ("plan", "verify"):
        sql = cmp_erasure.build_sql(cmp_erasure.SqlRequest(EMAIL, mode))
        assert "\nCOMMIT;" not in sql and sql.rstrip().endswith("ROLLBACK;")


def test_transport_is_required():
    with pytest.raises(cmp_erasure.CmpErasureError) as exc:
        cmp_erasure.psql_command({})
    assert exc.value.code == "transport_missing"
    cmd = cmp_erasure.psql_command({"DTC_CMP_PSQL": "ssh host 'sudo psql' -d cmp"})
    assert cmd[:3] == ["ssh", "host", "sudo psql"] and "ON_ERROR_STOP=1" in cmd


def test_cmp_cli_requires_confirm_and_backup(tmp_path):
    manifest = tmp_path / "cmp.json"
    manifest.write_text("{}")
    runner = CliRunner()
    base = ["privacy", "cmp", "apply", "--email", EMAIL, "--preview-token", "t"]
    with (
        patch.dict("os.environ", {"DTC_CMP_PSQL": "psql"}),
        patch("dtc_cli.commands.privacy.privacy_backup.check_manifest") as check,
        patch("dtc_cli.commands.privacy.cmp_erasure.apply", return_value={"applied": True}) as run,
    ):
        assert runner.invoke(cli, [*base, "--confirm"]).exit_code == 2
        assert runner.invoke(cli, [*base, "--backup-manifest", str(manifest)]).exit_code == 2
        run.assert_not_called()
        check.return_value = {"s3_uri": "s3://b/k", "created_at": "now"}
        result = runner.invoke(cli, [*base, "--backup-manifest", str(manifest), "--confirm"])
        assert result.exit_code == 0, result.output
        check.assert_called_once_with(str(manifest), "cmp")
        assert run.call_args.kwargs == {"token": "t", "allow_other_addresses": False}
        assert json.loads(result.output)["backup"]["s3_uri"] == "s3://b/k"

        run.side_effect = cmp_erasure.CmpErasureError("stale_preview", "again")
        result = runner.invoke(cli, [*base, "--backup-manifest", str(manifest), "--confirm"])
        assert result.exit_code == 1 and "stale_preview" in result.output


def test_cmp_verify_exit_code():
    runner = CliRunner()
    with (
        patch.dict("os.environ", {"DTC_CMP_PSQL": "psql"}),
        patch("dtc_cli.commands.privacy.cmp_erasure.verify") as verify,
    ):
        verify.return_value = {"verified": False, "remaining_mentions": {"t.c": 1}}
        assert runner.invoke(cli, ["privacy", "cmp", "verify", "--email", EMAIL]).exit_code == 1
        verify.return_value = {"verified": True}
        assert runner.invoke(cli, ["privacy", "cmp", "verify", "--email", EMAIL]).exit_code == 0


def _fake_aws(tmp_path, length):
    script = tmp_path / "aws"
    script.write_text(
        f'#!/bin/sh\n[ "$1" = s3api ] && echo \'{{"ContentLength": {length}}}\' && exit 0\nexit 2\n'
    )
    script.chmod(0o755)
    return str(script)


def _manifest(tmp_path, **overrides):
    data = {
        "kind": "dtc.privacy.pre-erasure-backup.v1",
        "database": "cmp",
        "created_at": datetime.now(UTC).isoformat(),
        "dump_bytes": 1234,
        "dump_sha256": "0" * 64,
        "s3_uri": "s3://bucket/cmp/x.dump",
        "s3_sha256_verified": True,
        "restore": {"ok": True, "tables_expected": 53, "tables_restored": 53},
        **overrides,
    }
    path = tmp_path / "m.json"
    path.write_text(json.dumps(data))
    return path


def test_backup_manifest_gate(tmp_path, monkeypatch):
    monkeypatch.setenv("DTC_AWS", _fake_aws(tmp_path, 1234))
    assert privacy_backup.check_manifest(_manifest(tmp_path), "cmp")["s3_uri"].endswith("x.dump")
    cases = {
        "backup_invalid": [
            {"database": "website"},
            {"restore": {"ok": False}},
            {"s3_sha256_verified": False},
            {"kind": "other"},
        ],
        "backup_stale": [{"created_at": (datetime.now(UTC) - timedelta(hours=7)).isoformat()}],
        "backup_missing": [{"dump_bytes": 99}],
    }
    for code, variants in cases.items():
        for overrides in variants:
            with pytest.raises(privacy_backup.BackupError) as exc:
                privacy_backup.check_manifest(_manifest(tmp_path, **overrides), "cmp")
            assert exc.value.code == code, overrides
    with pytest.raises(privacy_backup.BackupError) as exc:
        privacy_backup.check_manifest(tmp_path / "absent.json", "cmp")
    assert exc.value.code == "backup_missing"


def test_backup_requires_configuration(monkeypatch):
    monkeypatch.delenv("DTC_PG_DUMP_CMP", raising=False)
    monkeypatch.delenv(privacy_backup.S3_PREFIX_ENV, raising=False)
    with pytest.raises(privacy_backup.BackupError) as exc:
        privacy_backup.create_backup("cmp")
    assert exc.value.code == "s3_prefix_missing"
    with pytest.raises(privacy_backup.BackupError) as exc:
        privacy_backup.dump_command("cmp", {})
    assert exc.value.code == "transport_missing"
