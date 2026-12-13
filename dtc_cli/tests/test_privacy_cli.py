from unittest.mock import Mock, patch

from click.testing import CliRunner
from dtc_cli.cli import cli

EMAIL = "synthetic@example.test"


def test_public_cli_preview_apply_and_verify(tmp_path):
    manifest = tmp_path / "website.manifest.json"
    manifest.write_text("{}")
    client = Mock()
    runner = CliRunner()
    with (
        patch("dtc_cli.commands.privacy.get_client", return_value=client),
        patch("dtc_cli.commands.privacy.privacy_backup.check_manifest") as check,
    ):
        client.post.return_value = {"counts": {"accounts.User": 1}, "preview_token": "preview"}
        result = runner.invoke(cli, ["privacy", "erasure", "preview", "--email", EMAIL])
        assert result.exit_code == 0
        client.post.assert_called_once_with(
            "/api/v1/admin/privacy/erasure/inspect", json_body={"email": EMAIL, "mode": "preview"}
        )
        client.post.reset_mock()
        apply = ["privacy", "erasure", "apply", "--email", EMAIL, "--preview-token", "preview"]
        # No backup manifest: refused before any API call.
        assert runner.invoke(cli, [*apply, "--confirm"]).exit_code == 2
        apply += ["--backup-manifest", str(manifest)]
        assert runner.invoke(cli, apply).exit_code == 2
        client.post.assert_not_called()
        assert runner.invoke(cli, [*apply, "--confirm"]).exit_code == 0
        check.assert_called_once_with(str(manifest), "website")
        assert client.post.call_args.args == ("/api/v1/admin/privacy/erasure/apply",)
        assert client.post.call_args.kwargs["json_body"]["confirmed"] is True
        assert client.post.call_args.kwargs["idempotency_key"]

        client.post.return_value = {"verified": False}
        verify = ["privacy", "erasure", "verify", "--email", EMAIL]
        assert runner.invoke(cli, verify).exit_code == 1
        client.post.return_value = {"verified": True}
        assert runner.invoke(cli, verify).exit_code == 0


def test_website_apply_stops_when_backup_gate_fails(tmp_path):
    from dtc_cli.privacy_backup import BackupError

    manifest = tmp_path / "m.json"
    manifest.write_text("{}")
    client = Mock()
    with (
        patch("dtc_cli.commands.privacy.get_client", return_value=client),
        patch(
            "dtc_cli.commands.privacy.privacy_backup.check_manifest",
            side_effect=BackupError("backup_stale", "too old"),
        ),
    ):
        result = CliRunner().invoke(
            cli,
            [
                "privacy",
                "erasure",
                "apply",
                "--email",
                EMAIL,
                "--preview-token",
                "p",
                "--confirm",
                "--backup-manifest",
                str(manifest),
            ],
        )
    assert result.exit_code == 1
    assert "backup_stale" in result.output
    client.post.assert_not_called()
