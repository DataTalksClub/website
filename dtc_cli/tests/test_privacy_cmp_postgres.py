"""End-to-end CMP erasure against Postgres 16 with the real CMP schema.

Opt-in (needs Docker): ``DTC_CMP_INTEGRATION=1 pytest dtc_cli/tests``. The
schema fixture is a schema-only dump of the retained database; the seed is
synthetic and uses reserved domains only.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import time
from pathlib import Path

import pytest
from click.testing import CliRunner
from dtc_cli.cli import cli

from dtc_cli import cmp_erasure, privacy_backup

pytestmark = pytest.mark.skipif(
    os.environ.get("DTC_CMP_INTEGRATION") != "1", reason="set DTC_CMP_INTEGRATION=1 (Docker)"
)
FIXTURES = Path(__file__).parent / "fixtures"
SUBJECT = " Subject@Example.test "


def _docker(*args, **kwargs):
    return subprocess.run(["docker", *args], check=True, capture_output=True, **kwargs)


@pytest.fixture(scope="module")
def container():
    name = f"dtc-cmp-test-{secrets.token_hex(4)}"
    try:
        _docker(
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "--network",
            "none",
            "-e",
            "POSTGRES_PASSWORD=test",
            "postgres:16",
        )
        for _ in range(60):
            if (
                subprocess.run(
                    ["docker", "exec", name, "psql", "-U", "postgres", "-c", "select 1"],
                    capture_output=True,
                ).returncode
                == 0
            ):
                break
            time.sleep(1)
        yield name
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)


@pytest.fixture
def psql(container, monkeypatch):
    sql = (
        "drop database if exists cmp with (force);\ncreate database cmp;\n\\c cmp\n"
        + (FIXTURES / "cmp_schema.sql").read_text()
        + "\nSET search_path = public;\n"
        + (FIXTURES / "cmp_seed.sql").read_text()
    )
    _docker(
        "exec",
        "-i",
        container,
        "psql",
        "-U",
        "postgres",
        "-q",
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        "postgres",
        input=sql.encode(),
    )
    monkeypatch.setenv("DTC_CMP_PSQL", f"docker exec -i {container} psql -U postgres -d cmp")

    def query(statement):
        out = _docker("exec", container, "psql", "-U", "postgres", "-d", "cmp", "-XAtc", statement)
        return out.stdout.decode().strip()

    return query


def _run(*args):
    result = CliRunner().invoke(cli, ["privacy", "cmp", *args])
    return result.exit_code, result.output


def _apply(token, manifest, *extra):
    return _run(
        "apply",
        "--email",
        SUBJECT,
        "--preview-token",
        token,
        "--confirm",
        "--backup-manifest",
        str(manifest),
        *extra,
    )


@pytest.fixture
def manifest(tmp_path, monkeypatch):
    path = tmp_path / "cmp.manifest.json"
    path.write_text("{}")
    monkeypatch.setattr(
        privacy_backup,
        "check_manifest",
        lambda p, db: (
            {"s3_uri": "s3://test/cmp.dump", "created_at": "now"} if db == "cmp" else None
        ),
    )
    return path


def test_full_erasure_keeps_other_people(psql, manifest):
    code, out = _run("preview", "--email", SUBJECT)
    assert code == 0, out
    plan = json.loads(out)
    assert plan["counts"]["accounts_customuser"] == 1
    assert plan["counts"]["courses_courseregistration"] == 2
    assert plan["counts"]["django_session"] == 3
    assert plan["referred_registrations_detached"] == 1
    assert plan["mentions_to_redact"] == {
        "data_datamaileroutboxevent.response_payload": 1,
        "data_datamailersendaudit.error": 1,
        "data_datamailersendaudit.response_payload": 1,
    }
    # Preview changed nothing.
    assert psql("select count(*) from accounts_customuser") == "3"

    code, out = _run("verify", "--email", SUBJECT)
    assert code == 1 and json.loads(out)["verified"] is False

    code, out = _apply(plan["preview_token"], manifest)
    assert code == 0, out
    changed = json.loads(out)["changed"]
    assert changed["deleted:accounts_customuser"] == 1
    assert changed["detached:courses_courseregistration.referred_by"] == 1
    assert changed["removed:courses_wrappedstatistics.leaderboard"] == 1

    code, out = _run("verify", "--email", SUBJECT)
    assert code == 0, out

    # Other people's rows and look-alike addresses survive.
    assert psql("select string_agg(email, ',' order by id) from accounts_customuser") == (
        "other@example.test,jimsubject@example.test"
    )
    assert (
        psql(
            "select id::text || ':' || coalesce(referred_by_id::text, '-')"
            " from courses_courseregistration"
        )
        == "2:-"
    )
    assert psql("select count(*) from courses_peerreview") == "1"
    assert psql("select session_key from django_session") == "sessionother0001"
    assert psql("select reporter_id is null from courses_leaderboardcomplaint") == "t"
    payload = psql("select response_payload::text from data_datamaileroutboxevent")
    assert "xsubject@example.test" in payload and "subject@example.test.au" in payload
    assert '"subject@example.test"' not in payload
    assert psql("select leaderboard::text from courses_wrappedstatistics").count("student_id") == 1

    # Replaying the token after apply is refused.
    code, out = _apply(plan["preview_token"], manifest)
    assert code == 1 and "stale_preview" in out


def test_other_addresses_and_staff_block_apply(psql, manifest):
    psql(
        'insert into account_emailaddress (id, email, verified, "primary", user_id)'
        " values (9, 'alt@example.test', true, false, 1)"
    )
    plan = json.loads(_run("preview", "--email", SUBJECT)[1])
    assert plan["other_address_records"]["other_account_addresses"] == 1
    code, out = _apply(plan["preview_token"], manifest)
    assert code == 1 and "other_address_records_present" in out
    assert psql("select count(*) from accounts_customuser where id = 1") == "1"

    psql("update accounts_customuser set is_staff = true where id = 1")
    plan = json.loads(_run("preview", "--email", SUBJECT)[1])
    assert plan["blockers"]["staff_accounts"] == 1
    code, out = _apply(plan["preview_token"], manifest, "--allow-other-addresses")
    assert code == 1 and "protected_account" in out

    psql("update accounts_customuser set is_staff = false where id = 1")
    plan = json.loads(_run("preview", "--email", SUBJECT)[1])
    code, out = _apply(plan["preview_token"], manifest, "--allow-other-addresses")
    assert code == 0, out
    assert psql("select count(*) from account_emailaddress where email = 'alt@example.test'") == "0"


def test_changed_matches_invalidate_preview(psql, manifest):
    plan = json.loads(_run("preview", "--email", SUBJECT)[1])
    psql("delete from courses_applicationnotification")
    code, out = _apply(plan["preview_token"], manifest)
    assert code == 1 and "stale_preview" in out
    assert psql("select count(*) from accounts_customuser") == "3"


def test_other_connections_block_apply(psql, manifest, container):
    holder = subprocess.Popen(
        [
            "docker",
            "exec",
            container,
            "psql",
            "-U",
            "postgres",
            "-d",
            "cmp",
            "-c",
            "select pg_sleep(30)",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        time.sleep(2)
        plan = json.loads(_run("preview", "--email", SUBJECT)[1])
        assert plan["other_connections"] >= 1
        code, out = _apply(plan["preview_token"], manifest)
        assert code == 1 and "cmp_in_use" in out
        assert psql("select count(*) from accounts_customuser") == "3"
    finally:
        holder.kill()
        holder.wait()


def test_no_match_is_clean(psql):
    email = "nobody-" + secrets.token_hex(4) + "@example.invalid"
    result = cmp_erasure.preview(email, cmp_erasure.psql_command())
    assert result["counts"] == {} and result["found"] is False
    assert cmp_erasure.verify(email, cmp_erasure.psql_command())["verified"] is True
