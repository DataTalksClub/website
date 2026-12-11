from __future__ import annotations

import base64
import hashlib
import struct
import zlib
from unittest.mock import Mock, patch

import pytest
from click.testing import CliRunner
from dtc_cli.cli import cli
from dtc_cli.client import APIError

SLUG = "s26e02-from-ad-hoc-sql-to-ai-agents"
ROUTE = f"/api/v1/admin/podcast/episodes/{SLUG}/pictures/download"


def _png(width: int, height: int) -> bytes:
    def chunk(name: bytes, data: bytes = b"") -> bytes:
        return (
            struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes((width + 1) * height)))
        + chunk(b"IEND")
    )


def _picture(image: bytes, width: int, height: int) -> dict:
    return {
        "image_base64": base64.b64encode(image).decode("ascii"),
        "sha256": hashlib.sha256(image).hexdigest(),
        "width": width,
        "height": height,
        "content_type": "image/png",
        "size_bytes": len(image),
    }


def _result(variant: str, image: bytes, width: int, height: int, **overrides) -> dict:
    result = {
        "slug": SLUG,
        "title": "From Ad-Hoc SQL to AI Agents",
        "series": "DataTalks.Club · S26 E2",
        "template": "dtc-podcast-episode",
        "format": variant if variant == "spotify" else "youtube",
        "variant": variant,
        "stored": [],
        "pictures": {variant: _picture(image, width, height)},
    }
    result.update(overrides)
    return result


@pytest.mark.parametrize(
    ("platform", "variant", "dimensions", "filename"),
    [
        ("spotify", "spotify", (1400, 1400), f"podcast-{SLUG}-spotify.png"),
        ("youtube", "poster", (1280, 720), f"podcast-{SLUG}-youtube.png"),
    ],
)
def test_download_writes_the_picture_at_the_formats_exact_dimensions(
    tmp_path, monkeypatch, platform, variant, dimensions, filename
) -> None:
    monkeypatch.chdir(tmp_path)
    image = _png(*dimensions)
    client = Mock()
    client.get.return_value = _result(variant, image, *dimensions)
    with patch("dtc_cli.commands.podcast.get_client", return_value=client) as get_client:
        result = CliRunner().invoke(
            cli, ["podcast", "pictures", "download", SLUG, "--format", platform]
        )
    assert result.exit_code == 0, result.output
    # Named after the episode and the format, and byte-identical to the render.
    assert (tmp_path / filename).read_bytes() == image
    assert result.output == f"Saved {filename}\n"
    client.get.assert_called_once_with(ROUTE, params={"format": platform})
    get_client.assert_called_once_with(timeout=95.0)  # a cold renderer takes up to 90 s


def test_download_honours_an_explicit_png_destination(tmp_path) -> None:
    image = _png(1400, 1400)
    client = Mock()
    client.get.return_value = _result("spotify", image, 1400, 1400)
    target = tmp_path / "covers" / "spotify.png"
    with patch("dtc_cli.commands.podcast.get_client", return_value=client):
        result = CliRunner().invoke(
            cli,
            [
                "podcast",
                "pictures",
                "download",
                SLUG,
                "--format",
                "spotify",
                "--output",
                str(target),
            ],
        )
    assert result.exit_code == 0, result.output
    assert target.read_bytes() == image
    assert sorted(path.name for path in tmp_path.iterdir()) == ["covers"]


@pytest.mark.parametrize(
    "corruption",
    ["binary-dimensions", "metadata-dimensions", "base64", "digest", "signature", "size", "stored"],
)
def test_download_rejects_an_invalid_response_before_writing(
    tmp_path, monkeypatch, corruption
) -> None:
    monkeypatch.chdir(tmp_path)
    image = _png(1400, 1400)
    if corruption == "binary-dimensions":
        image = _png(1000, 1000)  # a 1000 card is not the 1400 cover
    elif corruption == "signature":
        image = b"HTML" + image[4:]
    result = _result("spotify", image, 1400, 1400)
    picture = result["pictures"]["spotify"]
    picture.update(
        {
            "metadata-dimensions": {"height": 1000},
            "base64": {"image_base64": "not base64"},
            "digest": {"sha256": "0" * 64},
            "size": {"size_bytes": len(image) + 1},
        }.get(corruption, {})
    )
    if corruption == "stored":
        result["stored"] = ["card"]
    client = Mock()
    client.get.return_value = result
    with patch("dtc_cli.commands.podcast.get_client", return_value=client):
        outcome = CliRunner().invoke(
            cli, ["podcast", "pictures", "download", SLUG, "--format", "spotify"]
        )
    assert outcome.exit_code == 1
    assert "invalid" in outcome.output
    assert not list(tmp_path.iterdir())


def test_download_never_replaces_an_existing_file(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "spotify.png"
    target.write_bytes(b"keep this")
    client = Mock()
    client.get.return_value = _result("spotify", _png(1400, 1400), 1400, 1400)
    args = [
        "podcast",
        "pictures",
        "download",
        SLUG,
        "--format",
        "spotify",
        "--output",
        str(target),
    ]
    with patch("dtc_cli.commands.podcast.get_client", return_value=client):
        result = CliRunner().invoke(cli, args)
    assert result.exit_code == 1
    assert "File already exists" in result.output
    assert target.read_bytes() == b"keep this"


def test_an_absent_slug_is_reported_and_writes_nothing(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    client = Mock()
    client.get.side_effect = APIError(
        f"episode_not_found: No published episode has slug {SLUG}. [request_id=req-1]"
    )
    with patch("dtc_cli.commands.podcast.get_client", return_value=client):
        result = CliRunner().invoke(
            cli, ["podcast", "pictures", "download", SLUG, "--format", "youtube"]
        )
    assert result.exit_code == 1
    assert f"Error: episode_not_found: No published episode has slug {SLUG}." in result.output
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ([SLUG, "--format", "meetup"], "Invalid value"),  # an event format is not an episode's
        ([SLUG], "--format"),
        (["", "--format", "spotify"], "not found"),
        (["a/b", "--format", "spotify"], "not found"),
        ([SLUG, "--format", "spotify", "--output", "cover.jpg"], ".png"),
    ],
)
def test_download_refuses_what_it_cannot_honour(tmp_path, arguments, message) -> None:
    with patch("dtc_cli.commands.podcast.get_client", return_value=Mock()) as client:
        result = CliRunner().invoke(cli, ["podcast", "pictures", "download", *arguments])
    assert result.exit_code != 0
    assert message in result.output
    client.get.assert_not_called()


def test_the_episode_command_is_discoverable_next_to_the_event_one() -> None:
    runner = CliRunner()
    groups = runner.invoke(cli, ["--help"])
    assert groups.exit_code == 0
    assert "podcast" in groups.output  # a top-level group, like events
    command = runner.invoke(cli, ["podcast", "--help"]).output
    assert "pictures" in command
    help_text = runner.invoke(cli, ["podcast", "pictures", "download", "--help"]).output
    for expected in ("--format", "spotify", "youtube", "1400", "1280", "--output"):
        assert expected in help_text
    assert "events" in runner.invoke(cli, ["events", "pictures", "download", "--help"]).output


def test_an_episode_and_an_event_are_downloaded_from_their_own_routes(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    event_image = _png(1280, 720)
    episode_image = _png(1400, 1400)
    client = Mock()
    client.get.side_effect = [
        {"public_id": 471, "stored": [], "pictures": {"poster": _picture(event_image, 1280, 720)}},
        _result("spotify", episode_image, 1400, 1400),
    ]
    with (
        patch("dtc_cli.commands.podcast.get_client", return_value=client),
        patch("dtc_cli.commands.events.get_client", return_value=client),
    ):
        event = CliRunner().invoke(
            cli, ["events", "pictures", "download", "471", "--format", "youtube"]
        )
        episode = CliRunner().invoke(
            cli, ["podcast", "pictures", "download", SLUG, "--format", "spotify"]
        )
    assert event.exit_code == 0, event.output
    assert episode.exit_code == 0, episode.output
    assert [call.args[0] for call in client.get.call_args_list] == [
        "/api/v1/admin/events/471/pictures/download",
        ROUTE,
    ]
    assert (tmp_path / "event-471-youtube.png").read_bytes() == event_image
    assert (tmp_path / f"podcast-{SLUG}-spotify.png").read_bytes() == episode_image
