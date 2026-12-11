"""What every ``dtc <group> pictures download`` checks before it writes a picture.

The management API returns a rendered picture inline with the facts about it.
The CLI trusts none of them: the bytes must be a PNG whose own header carries
exactly the dimensions the asked-for format promises, in the size and with the
SHA-256 the response names.  So a picture is never resized, never stretched to
reach a size, and never written over an existing file.
"""

from __future__ import annotations

import base64
import hashlib
import struct
from pathlib import Path
from typing import Any

import click

PNG_HEADER = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
PNG_END = b"\x00\x00\x00\x00IEND\xaeB\x60\x82"


def validated_png(picture: Any, dimensions: tuple[int, int], *, error: str) -> bytes:
    """The picture's bytes, once its PNG, exact dimensions, size and SHA-256 check out."""

    try:
        image = base64.b64decode(picture["image_base64"], validate=True)
    except (KeyError, TypeError, ValueError) as exc:
        raise click.ClickException(error) from exc
    if (
        picture.get("content_type") != "image/png"
        or (picture.get("width"), picture.get("height")) != dimensions
        or picture.get("size_bytes") != len(image)
        or not image.startswith(PNG_HEADER)
        or not image.endswith(PNG_END)
        or len(image) < 45
        or struct.unpack_from(">II", image, len(PNG_HEADER)) != dimensions
        or picture.get("sha256") != hashlib.sha256(image).hexdigest()
    ):
        raise click.ClickException(error)
    return image


def write_new_file(target: Path, image: bytes, *, create_parent: bool = False) -> None:
    """Write the picture to a new file; an existing file is never replaced."""

    try:
        if create_parent:
            target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as file:
            file.write(image)
    except FileExistsError as exc:
        raise click.ClickException(f"File already exists: {target}") from exc
    except OSError as exc:
        raise click.ClickException(f"Could not write {target}: {exc.strerror}") from exc
