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


@pytest.mark.parametrize(
    ("reference", "platform", "variant", "dimensions"),
    [
        ("471", "meetup", "card", (1000, 1000)),
        ("example-event", "youtube", "poster", (1280, 720)),
        ("11111111-1111-1111-1111-111111111111", "meetup", "card", (1000, 1000)),
    ],
)
def test_download_names_and_verifies_the_render_only_result(
    tmp_path, monkeypatch, reference, platform, variant, dimensions
) -> None:
    monkeypatch.chdir(tmp_path)
    image = _png(*dimensions)
    client = Mock()
    client.get.return_value = {
        "public_id": 471,
        "stored": [],
        "pictures": {variant: _picture(image, *dimensions)},
    }
    with patch("dtc_cli.commands.events.get_client", return_value=client):
        result = CliRunner().invoke(
            cli, ["events", "pictures", "download", reference, "--format", platform]
        )
    assert result.exit_code == 0, result.output
    assert (tmp_path / f"event-471-{platform}.png").read_bytes() == image
    client.get.assert_called_once_with(
        f"/api/v1/admin/events/{reference}/pictures/download",
        params={"format": platform},
    )


@pytest.mark.parametrize(
    "corruption",
    ["binary-dimensions", "metadata-dimensions", "base64", "digest", "signature", "size"],
)
def test_download_rejects_invalid_png_responses_before_writing(tmp_path, corruption) -> None:
    image = _png(1000, 1000)
    if corruption == "binary-dimensions":
        image = _png(1000, 999)
    elif corruption == "signature":
        image = b"HTML" + image[4:]
    picture = _picture(image, 1000, 1000)
    picture.update(
        {
            "metadata-dimensions": {"height": 999},
            "base64": {"image_base64": "not base64"},
            "digest": {"sha256": "0" * 64},
            "size": {"size_bytes": len(image) + 1},
        }.get(corruption, {})
    )
    client = Mock()
    client.get.return_value = {"public_id": 471, "stored": [], "pictures": {"card": picture}}
    output = tmp_path / "export.png"
    with patch("dtc_cli.commands.events.get_client", return_value=client):
        result = CliRunner().invoke(
            cli,
            [
                "events",
                "pictures",
                "download",
                "471",
                "--format",
                "meetup",
                "--output",
                str(output),
            ],
        )
    assert result.exit_code == 1
    assert "invalid PNG" in result.output
    assert not output.exists()


def test_download_preserves_existing_files_and_reports_api_denials(tmp_path) -> None:
    output = tmp_path / "export.png"
    output.write_bytes(b"keep this")
    args = ["events", "pictures", "download", "471", "--format", "youtube", "--output", str(output)]
    client = Mock()
    client.get.return_value = {
        "public_id": 471,
        "stored": [],
        "pictures": {"poster": _picture(_png(1280, 720), 1280, 720)},
    }
    with patch("dtc_cli.commands.events.get_client", return_value=client):
        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 1
        assert "File already exists" in result.output
        client.get.side_effect = APIError("permission_denied: Not allowed.")
        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 1
        assert "permission_denied" in result.output
    assert output.read_bytes() == b"keep this"
