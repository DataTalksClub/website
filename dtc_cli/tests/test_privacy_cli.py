from unittest.mock import Mock, patch

from click.testing import CliRunner
from dtc_cli.cli import cli

EMAIL = "synthetic@example.test"


def test_public_cli_preview_apply_and_verify():
    client = Mock()
    runner = CliRunner()
    with patch("dtc_cli.commands.privacy.get_client", return_value=client):
        client.post.return_value = {"counts": {"accounts.User": 1}, "preview_token": "preview"}
        result = runner.invoke(cli, ["privacy", "erasure", "preview", "--email", EMAIL])
        assert result.exit_code == 0
        client.post.assert_called_once_with(
            "/api/v1/admin/privacy/erasure/inspect", json_body={"email": EMAIL, "mode": "preview"}
        )
        client.post.reset_mock()
        apply = ["privacy", "erasure", "apply", "--email", EMAIL, "--preview-token", "preview"]
        assert runner.invoke(cli, apply).exit_code == 2
        client.post.assert_not_called()
        assert runner.invoke(cli, [*apply, "--confirm"]).exit_code == 0
        assert client.post.call_args.args == ("/api/v1/admin/privacy/erasure/apply",)
        assert client.post.call_args.kwargs["json_body"]["confirmed"] is True
        assert client.post.call_args.kwargs["idempotency_key"]

        client.post.return_value = {"verified": False}
        verify = ["privacy", "erasure", "verify", "--email", EMAIL]
        assert runner.invoke(cli, verify).exit_code == 1
        client.post.return_value = {"verified": True}
        assert runner.invoke(cli, verify).exit_code == 0
