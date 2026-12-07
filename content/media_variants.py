"""Responsive WebP width variants of the published raster images.

An article screenshot is published at the size it was captured -- often 2-3
thousand pixels wide and several hundred kilobytes of PNG -- and the reading
column draws it at a few hundred CSS pixels.  This module derives smaller WebP
copies on demand from the verified original, so a page can offer the browser a
``srcset`` while the original stays one click away.

The variant URL names the original's checksum::

    /images/_w/<width>/<sha256[:12]>/<media path>.webp

so it is content-addressed: the bytes behind a URL never change, and the
browser may keep it for a year.  A URL whose digest no longer matches the
published original redirects to the current one instead of serving stale bytes.
Only the widths in ``VARIANT_WIDTHS`` exist, and only below the original's own
width, so a request cannot make the server encode arbitrary sizes.  Nothing is
stored: the encoded bytes are kept in a small in-process cache and by the edge.
"""

from __future__ import annotations

import io
import threading
from collections import OrderedDict
from typing import Any

from PIL import Image

from content import catalogue
from content.media_store import media_store, read_media_object, record_checksum

#: The widths a variant may have, in pixels.  800 covers a phone column at 2x
#: and the article's capped figure at 1x; 1200/1600 cover high-density desktops.
VARIANT_WIDTHS = (480, 800, 1200, 1600)
VARIANT_CONTENT_TYPES = frozenset({"image/png", "image/jpeg"})
DIGEST_LENGTH = 12
WEBP_QUALITY = 82
#: Variants are content-addressed, so the browser and edge may keep them for a year.
VARIANT_CACHE_CONTROL = "public, max-age=31536000, immutable"
URL_PREFIX = "/images/_w/"
#: Encoded variants kept per process (a 1600w screenshot is ~100 KB).
CACHE_ENTRIES = 128

_cache: OrderedDict[tuple[str, int], bytes] = OrderedDict()
_cache_lock = threading.Lock()


class VariantTooWide(ValueError):
    """The requested width is not smaller than the original: there is no variant."""


def _digest(record: dict[str, Any]) -> str:
    return record_checksum(record)[:DIGEST_LENGTH]


def variant_record(public_path: str) -> dict[str, Any] | None:
    """The published raster record behind ``public_path``, or ``None``."""

    record = catalogue.media_at(public_path)
    if record is None or record.get("content_type") not in VARIANT_CONTENT_TYPES:
        return None
    return record


def variant_url(public_path: str, record: dict[str, Any], width: int) -> str:
    return f"{URL_PREFIX}{width}/{_digest(record)}/{public_path.removeprefix('/images/')}.webp"


def srcset(public_path: str, natural_width: int) -> str:
    """The WebP ``srcset`` for an image ``natural_width`` pixels wide, or ``""``.

    Empty when the path is not a published PNG/JPEG or no variant width is
    smaller than the original -- the page then offers the original alone.
    """

    if not public_path.startswith("/images/") or natural_width <= 0:
        return ""
    widths = [width for width in VARIANT_WIDTHS if width < natural_width]
    if not widths:
        return ""
    record = variant_record(public_path)
    if record is None:
        return ""
    return ", ".join(f"{variant_url(public_path, record, width)} {width}w" for width in widths)


def is_current(record: dict[str, Any], digest: str) -> bool:
    return _digest(record) == digest


def render_variant(record: dict[str, Any], width: int) -> bytes:
    """The WebP bytes of ``record`` scaled to ``width`` pixels wide."""

    key = (record_checksum(record), width)
    with _cache_lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    encoded = _encode(read_media_object(media_store(), record), width)
    with _cache_lock:
        _cache[key] = encoded
        while len(_cache) > CACHE_ENTRIES:
            _cache.popitem(last=False)
    return encoded


def _encode(payload: bytes, width: int) -> bytes:
    with Image.open(io.BytesIO(payload)) as source:
        source.load()
        mode = "RGBA" if "A" in source.getbands() or "transparency" in source.info else "RGB"
        image = source.convert(mode)
    if width >= image.width:
        raise VariantTooWide(width)
    height = max(1, round(image.height * width / image.width))
    resized = image.resize((width, height), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    resized.save(out, "WEBP", quality=WEBP_QUALITY, method=4)
    return out.getvalue()
