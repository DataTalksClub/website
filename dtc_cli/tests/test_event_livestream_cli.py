"""Focused CLI tests for ``dtc events livestream`` (read/configure/retry)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from click.testing import CliRunner
from dtc_cli.cli import cli


def test_livestream_show_uses_the_event_ref_without_a_list_call() -> None:
    fake_client = MagicMock()
    fake_client.get.return_value = {"livestream": {"mode": "auto", "state": "waiting"}}
    with patch("dtc_cli.commands.events.get_client", return_value=fake_client):
        for ref in ("451", "hireable-with-ai-3", "11111111-1111-1111-1111-111111111111"):
            fake_client.get.reset_mock()
            result = CliRunner().invoke(cli, ["events", "livestream", "show", ref])
            assert result.exit_code == 0, result.output
            fake_client.get.assert_called_once_with(f"/api/v1/admin/events/{ref}/livestream")
    assert json.loads(result.output)["livestream"]["state"] == "waiting"


def test_livestream_read_alias_matches_show() -> None:
    fake_client = MagicMock()
    fake_client.get.return_value = {"livestream": {"mode": "manual"}}
    with patch("dtc_cli.commands.events.get_client", return_value=fake_client):
        result = CliRunner().invoke(cli, ["events", "livestream", "read", "469"])
    assert result.exit_code == 0, result.output
    fake_client.get.assert_called_once_with("/api/v1/admin/events/469/livestream")


def test_livestream_configure_sends_only_passed_flags() -> None:
    fake_client = MagicMock()
    fake_client.put.return_value = {"livestream": {"mode": "auto"}}
    with patch("dtc_cli.commands.events.get_client", return_value=fake_client):
        result = CliRunner().invoke(
            cli,
            [
                "events",
                "livestream",
                "configure",
                "451",
                "--mode",
                "auto",
                "--zoom-meeting-id",
                "812 3456 7890",
                "--privacy",
                "unlisted",
            ],
        )
    assert result.exit_code == 0, result.output
    fake_client.put.assert_called_once_with(
        "/api/v1/admin/events/451/livestream",
        json_body={
            "mode": "auto",
            "zoom_meeting_id": "812 3456 7890",
            "privacy": "unlisted",
        },
    )


def test_livestream_configure_needs_a_flag_and_rejects_bad_mode() -> None:
    fake_client = MagicMock()
    with patch("dtc_cli.commands.events.get_client", return_value=fake_client):
        empty = CliRunner().invoke(cli, ["events", "livestream", "configure", "451"])
        bad = CliRunner().invoke(
            cli, ["events", "livestream", "configure", "451", "--mode", "live"]
        )
    assert empty.exit_code != 0
    assert bad.exit_code != 0
    fake_client.put.assert_not_called()


def test_livestream_retry_posts_to_the_retry_route() -> None:
    fake_client = MagicMock()
    fake_client.post.return_value = {"livestream": {"state": "waiting"}}
    with patch("dtc_cli.commands.events.get_client", return_value=fake_client):
        result = CliRunner().invoke(cli, ["events", "livestream", "retry", "469"])
    assert result.exit_code == 0, result.output
    fake_client.post.assert_called_once_with("/api/v1/admin/events/469/livestream/retry")
