"""CLI transport tests for the read-only and confirmed launch commands."""

import json
from unittest.mock import MagicMock, patch

from click.testing import CliRunner
from dtc_cli.cli import cli
from dtc_cli.client import APIError

EVENT_ID = "11111111-1111-1111-1111-111111111111"
STATUS = {"launch": {"event": {"id": EVENT_ID}, "if_match": '"rev-123"', "job": None}}


def test_status_is_get_only_and_resolves_normal_event_references() -> None:
    client = MagicMock()
    client.get.return_value = STATUS
    with patch("dtc_cli.commands.events.get_client", return_value=client):
        for ref in ("451", "weekly-event", EVENT_ID):
            client.get.reset_mock()
            result = CliRunner().invoke(cli, ["events", "launch", "status", ref])
            assert result.exit_code == 0, result.output
            assert json.loads(result.output) == STATUS
            client.get.assert_called_once_with(
                f"/api/v1/admin/events/{ref}", params={"view": "launch"}
            )
        client.post.assert_not_called()


def test_now_requires_confirmation_and_targets_resolved_uuid_with_revision() -> None:
    client = MagicMock()
    client.get.return_value = STATUS
    client.post.return_value = {"job_id": EVENT_ID, "enqueued": True}
    with patch("dtc_cli.commands.events.get_client", return_value=client):
        args = ["events", "launch", "now", "weekly-event"]
        missing_confirmation = CliRunner().invoke(cli, args)
        assert missing_confirmation.exit_code != 0
        client.get.assert_not_called()
        client.post.assert_not_called()

        for fallback in (None, "https://youtu.be/abcDeFG1234"):
            client.post.reset_mock()
            flags = [] if fallback is None else ["--youtube-url", fallback]
            result = CliRunner().invoke(cli, [*args, "--yes", *flags])
            assert result.exit_code == 0, result.output
            assert json.loads(result.output) == client.post.return_value
            payload = (
                {"confirmed": True}
                if fallback is None
                else {"confirmed": True, "youtube_url": fallback}
            )
            client.post.assert_called_once_with(
                f"/api/v1/admin/events/{EVENT_ID}/launch",
                json_body=payload,
                extra_headers={"If-Match": '"rev-123"'},
            )


def test_old_server_without_launch_status_never_gets_a_launch_write() -> None:
    client = MagicMock()
    client.get.return_value = {"event": {"id": EVENT_ID}}
    with patch("dtc_cli.commands.events.get_client", return_value=client):
        result = CliRunner().invoke(cli, ["events", "launch", "now", EVENT_ID, "--yes"])
    assert result.exit_code != 0
    assert "does not expose event launch status" in result.output
    client.post.assert_not_called()


def test_now_preserves_reviewed_revision_and_surfaces_conflict() -> None:
    client = MagicMock()
    client.get.return_value = STATUS
    client.post.side_effect = APIError(
        "revision_conflict: Launch details changed.", status_code=409
    )
    with patch("dtc_cli.commands.events.get_client", return_value=client):
        result = CliRunner().invoke(
            cli, ["events", "launch", "now", EVENT_ID, "--yes", "--if-match", '"rev-100"']
        )
    assert result.exit_code != 0
    assert isinstance(result.exception, APIError)
    assert "revision_conflict" in str(result.exception)
    client.post.assert_called_once_with(
        f"/api/v1/admin/events/{EVENT_ID}/launch",
        json_body={"confirmed": True},
        extra_headers={"If-Match": '"rev-100"'},
    )
