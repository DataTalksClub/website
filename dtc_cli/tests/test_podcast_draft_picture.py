"""``dtc podcast pictures draft``: a recorded episode's artwork before publication."""

from __future__ import annotations

from unittest.mock import Mock, patch

import pytest
from click.testing import CliRunner
from dtc_cli.cli import cli
from dtc_cli.client import APIError
from tests.test_podcast_picture_download import _png, _result

SLUG = "s26e03-how-reliable-are-ai-agents-that-query-live-data"
ROUTE = f"/api/v1/admin/podcast/episodes/{SLUG}/pictures/draft"
PUBLISHED_ROUTE = f"/api/v1/admin/podcast/episodes/{SLUG}/pictures/download"


def _draft(variant: str, dimensions: tuple[int, int], **overrides) -> tuple[bytes, dict]:
    image = _png(*dimensions)
    result = _result(
        variant,
        image,
        *dimensions,
        slug=SLUG,
        title="How Reliable Are AI Agents That Query Live Data",
        series="DataTalks.Club · S26 E3",
        published=False,
        public_id=456,
    )
    result.update(overrides)
    return image, result


@pytest.mark.parametrize(
    ("platform", "variant", "dimensions"),
    [("spotify", "spotify", (1400, 1400)), ("youtube", "poster", (1280, 720))],
)
def test_draft_writes_the_recorded_episodes_picture_at_exact_dimensions(
    tmp_path, monkeypatch, platform, variant, dimensions
) -> None:
    monkeypatch.chdir(tmp_path)
    image, response = _draft(variant, dimensions)
    client = Mock()
    client.get.return_value = response
    with patch("dtc_cli.commands.podcast.get_client", return_value=client) as get_client:
        result = CliRunner().invoke(
            cli,
            ["podcast", "pictures", "draft", SLUG, "--event", "456", "--format", platform],
        )
    assert result.exit_code == 0, result.output
    filename = f"podcast-{SLUG}-{platform}.png"
    assert (tmp_path / filename).read_bytes() == image
    assert result.output == (
        f"Saved {filename}\n"
        "DataTalks.Club · S26 E3 · How Reliable Are AI Agents That Query Live Data"
        " (not published)\n"
    )
    # Only the draft route is read, never the published one.
    client.get.assert_called_once_with(ROUTE, params={"event": "456", "format": platform})
    get_client.assert_called_once_with(timeout=95.0)


def test_draft_never_replaces_an_existing_file(tmp_path) -> None:
    target = tmp_path / "cover.png"
    target.write_bytes(b"keep this")
    client = Mock()
    client.get.return_value = _draft("spotify", (1400, 1400))[1]
    with patch("dtc_cli.commands.podcast.get_client", return_value=client):
        result = CliRunner().invoke(
            cli,
            [
                "podcast",
                "pictures",
                "draft",
                SLUG,
                "--event",
                "456",
                "--format",
                "spotify",
                "--output",
                str(target),
            ],
        )
    assert result.exit_code == 1
    assert "File already exists" in result.output
    assert target.read_bytes() == b"keep this"


@pytest.mark.parametrize(
    "overrides",
    [
        {"stored": ["card"]},
        {"slug": "s26e02-from-ad-hoc-sql-to-ai-agents"},
        {"format": "youtube"},
    ],
)
def test_draft_rejects_a_response_for_something_else(tmp_path, monkeypatch, overrides) -> None:
    monkeypatch.chdir(tmp_path)
    client = Mock()
    client.get.return_value = _draft("spotify", (1400, 1400), **overrides)[1]
    with patch("dtc_cli.commands.podcast.get_client", return_value=client):
        result = CliRunner().invoke(
            cli,
            ["podcast", "pictures", "draft", SLUG, "--event", "456", "--format", "spotify"],
        )
    assert result.exit_code == 1
    assert "invalid" in result.output
    assert not list(tmp_path.iterdir())


def test_draft_rejects_a_stretched_picture(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _, response = _draft("spotify", (1400, 1400))
    # A 1000 card relabelled as the 1400 cover is refused, never written.
    response["pictures"]["spotify"] = _result("spotify", _png(1000, 1000), 1400, 1400)["pictures"][
        "spotify"
    ]
    client = Mock()
    client.get.return_value = response
    with patch("dtc_cli.commands.podcast.get_client", return_value=client):
        result = CliRunner().invoke(
            cli,
            ["podcast", "pictures", "draft", SLUG, "--event", "456", "--format", "spotify"],
        )
    assert result.exit_code == 1
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ([SLUG, "--format", "spotify"], "--event"),
        ([SLUG, "--event", "  ", "--format", "spotify"], "--event"),
        ([SLUG, "--event", "456"], "--format"),
        ([SLUG, "--event", "456", "--format", "meetup"], "Invalid value"),
        (["", "--event", "456", "--format", "spotify"], "not found"),
        ([SLUG, "--event", "456", "--format", "spotify", "--output", "c.jpg"], ".png"),
    ],
)
def test_draft_names_the_missing_input_before_calling_the_api(arguments, message) -> None:
    with patch("dtc_cli.commands.podcast.get_client", return_value=Mock()) as client:
        result = CliRunner().invoke(cli, ["podcast", "pictures", "draft", *arguments])
    assert result.exit_code != 0
    assert message in result.output
    client.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [
        "episode_published: Episode s26e03-x is published: download its picture with "
        "`dtc podcast pictures download`. [request_id=req-1]",
        "not_a_podcast_recording: Event 471 is not a podcast recording. [request_id=req-2]",
        "event_not_found: Event was not found. [request_id=req-3]",
        "invalid_episode_slug: s26-x is not an episode source slug. [request_id=req-4]",
    ],
)
def test_draft_reports_the_servers_refusal_and_writes_nothing(tmp_path, monkeypatch, error) -> None:
    monkeypatch.chdir(tmp_path)
    client = Mock()
    client.get.side_effect = APIError(error)
    with patch("dtc_cli.commands.podcast.get_client", return_value=client):
        result = CliRunner().invoke(
            cli,
            ["podcast", "pictures", "draft", SLUG, "--event", "456", "--format", "youtube"],
        )
    assert result.exit_code == 1
    assert f"Error: {error.split(' [')[0]}" in result.output
    assert not list(tmp_path.iterdir())


def test_draft_is_discoverable_beside_the_published_download() -> None:
    runner = CliRunner()
    listing = runner.invoke(cli, ["podcast", "pictures", "--help"]).output
    assert "draft" in listing and "download" in listing
    help_text = runner.invoke(cli, ["podcast", "pictures", "draft", "--help"]).output
    for expected in ("--event", "--format", "spotify", "youtube", "1400", "1280", "published"):
        assert expected in help_text
