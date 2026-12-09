"""Responsive WebP width variants of the published raster images.

An article screenshot is published at the size it was captured -- often 2-3
thousand pixels wide and several hundred kilobytes of PNG -- and the reading
column draws it at a few hundred CSS pixels.  This module derives smaller WebP
copies from the verified original, so a page can offer the browser a
``srcset`` while the original stays one click away.

The variant URL names the original's checksum::

    /images/_w/<width>/<sha256[:12]>/<media path>.webp

so it is content-addressed: the bytes behind a URL never change, and the
browser may keep it for a year.  A URL whose digest no longer matches the
published original redirects to the current one instead of serving stale bytes.
Only the widths in ``VARIANT_WIDTHS`` exist, and only below the original's own
width, so a request cannot make the server encode arbitrary sizes.

Encoded bytes are served through a three-tier cache -- per-process LRU, shared
Django cache (Redis in production), and pre-generated S3 objects under
``images/_w/...`` -- so web workers avoid downloading and re-encoding full-size
originals on cold edge misses.
"""

from __future__ import annotations

import io
import logging
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping
from typing import Any

from django.core.cache import caches
from PIL import Image

from content import catalogue
from content.media_store import (
    MediaStoreError,
    media_store,
    read_media_object,
    record_checksum,
    record_relative_path,
)

logger = logging.getLogger(__name__)

#: The widths a variant may have, in pixels.  96/192/256 cover avatars and
#: card thumbnails at 1x/2x/3x; 480/800/1200/1600 cover prose figures.
SMALL_VARIANT_WIDTHS = (96, 192, 256)
PROSE_VARIANT_WIDTHS = (480, 800, 1200, 1600)
VARIANT_WIDTHS = SMALL_VARIANT_WIDTHS + PROSE_VARIANT_WIDTHS
VARIANT_CONTENT_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})
DIGEST_LENGTH = 12
WEBP_QUALITY = 82
#: Method 2 is ~3x faster than method 4 on cold encodes with negligible size delta.
WEBP_METHOD = 2
#: Variants are content-addressed, so the browser and edge may keep them for a year.
VARIANT_CACHE_CONTROL = "public, max-age=31536000, immutable"
URL_PREFIX = "/images/_w/"
#: Encoded variants kept per process (avatars + thumbnails + prose figures).
CACHE_ENTRIES = 2048
CACHE_MAX_BYTES = 32 * 1024 * 1024
#: TTL for encoded variants in the shared Django cache (Redis in production).
SHARED_CACHE_TTL_SECONDS = 86400
SHARED_CACHE_KEY_PREFIX = "media_variant:v1:"
_SMALL_ONLY_PATH_PREFIXES = ("/images/authors/", "/images/books/")

_cache: OrderedDict[tuple[str, int], bytes] = OrderedDict()
_cache_bytes = 0
_cache_lock = threading.Lock()


class VariantTooWide(ValueError):
    """The requested width is not smaller than the original: there is no variant."""


def _digest(record: Mapping[str, Any]) -> str:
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

    Empty when the path is not a published PNG/JPEG/WebP or no variant width is
    smaller than the original -- the page then offers the original alone.
    """

    if not public_path.startswith("/images/") or natural_width <= 0:
        return ""
    widths = [width for width in PROSE_VARIANT_WIDTHS if width < natural_width]
    if not widths:
        return ""
    record = variant_record(public_path)
    if record is None:
        return ""
    return ", ".join(f"{variant_url(public_path, record, width)} {width}w" for width in widths)


def small_image(public_path: str, display_width: int, sizes: str = "") -> dict[str, str]:
    """Return digest-keyed ``src``, ``srcset``, and ``sizes`` for a small raster image.

    Falls back to ``public_path`` with an empty ``srcset`` when the path is not
    a published PNG/JPEG/WebP or the original is already smaller than the smallest
    variant.
    """

    if not public_path.startswith("/images/") or display_width <= 0:
        return {"src": public_path, "srcset": "", "sizes": ""}
    from core.request_cache import memoized

    def compute() -> dict[str, str]:
        fallback = {"src": public_path, "srcset": "", "sizes": ""}
        record = variant_record(public_path)
        if record is None:
            return fallback
        raw_width = record.get("width")
        if isinstance(raw_width, int) and raw_width > 0:
            widths = [
                w for w in VARIANT_WIDTHS if w < raw_width and w <= max(256, display_width * 2)
            ]
            if not widths:
                return fallback
        else:
            widths = [w for w in SMALL_VARIANT_WIDTHS if w <= max(192, display_width * 2)]
        src_width = next((w for w in widths if w >= display_width), widths[-1])
        return {
            "src": variant_url(public_path, record, src_width),
            "srcset": ", ".join(f"{variant_url(public_path, record, w)} {w}w" for w in widths),
            "sizes": sizes or f"{display_width}px",
        }

    return memoized(
        f"content.media_variants.small_image:{public_path}:{display_width}:{sizes}", compute
    )


def is_current(record: dict[str, Any], digest: str) -> bool:
    return _digest(record) == digest


def _variant_relative_path(record: Mapping[str, Any]) -> str:
    key = record.get("record_key")
    if isinstance(key, str) and key.startswith("images/"):
        return record_relative_path(record)
    return str(record.get("public_path", "")).removeprefix("/images/")


def variant_object_key(record: Mapping[str, Any], width: int, *, prefix: str = "") -> str:
    """Return the object-store key for one pre-generated WebP variant."""

    relative = _variant_relative_path(record)
    key = f"images/_w/{width}/{_digest(record)}/{relative}.webp"
    normalized = prefix.strip("/")
    return f"{normalized}/{key}" if normalized else key


def _shared_cache_key(checksum: str, width: int) -> str:
    return f"{SHARED_CACHE_KEY_PREFIX}{checksum}:{width}"


def _shared_cache_get(checksum: str, width: int) -> bytes | None:
    try:
        cached = caches["default"].get(_shared_cache_key(checksum, width))
    except Exception:
        return None
    return cached if isinstance(cached, bytes) else None


def _shared_cache_set(checksum: str, width: int, payload: bytes) -> None:
    try:
        caches["default"].set(
            _shared_cache_key(checksum, width),
            payload,
            timeout=SHARED_CACHE_TTL_SECONDS,
        )
    except Exception:
        return


def _local_cache_put(key: tuple[str, int], payload: bytes) -> None:
    global _cache_bytes
    with _cache_lock:
        previous = _cache.pop(key, None)
        if previous is not None:
            _cache_bytes -= len(previous)
        _cache[key] = payload
        _cache_bytes += len(payload)
        while len(_cache) > CACHE_ENTRIES or (_cache_bytes > CACHE_MAX_BYTES and len(_cache) > 1):
            _, evicted = _cache.popitem(last=False)
            _cache_bytes -= len(evicted)


def render_variant(record: dict[str, Any], width: int) -> bytes:
    """The WebP bytes of ``record`` scaled to ``width`` pixels wide."""

    checksum = record_checksum(record)
    key = (checksum, width)
    with _cache_lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]

    cached = _shared_cache_get(checksum, width)
    if cached is not None:
        _local_cache_put(key, cached)
        return cached

    store = media_store()
    object_key: str | None = None
    if hasattr(store, "fetch_variant"):
        object_key = variant_object_key(record, width, prefix=getattr(store, "prefix", ""))
        stored = store.fetch_variant(object_key)
        if stored is not None:
            _shared_cache_set(checksum, width, stored)
            _local_cache_put(key, stored)
            return stored

    encoded = _encode(read_media_object(store, record), width)
    if object_key is not None and hasattr(store, "put_variant"):
        store.put_variant(
            object_key,
            encoded,
            content_type="image/webp",
            cache_control=VARIANT_CACHE_CONTROL,
        )
    _shared_cache_set(checksum, width, encoded)
    _local_cache_put(key, encoded)
    return encoded


def _decode_image(payload: bytes) -> Image.Image:
    with Image.open(io.BytesIO(payload)) as source:
        source.load()
        mode = "RGBA" if "A" in source.getbands() or "transparency" in source.info else "RGB"
        return source.convert(mode)


def _encode_image(image: Image.Image, width: int) -> bytes:
    if width >= image.width:
        if width not in SMALL_VARIANT_WIDTHS:
            raise VariantTooWide(width)
        resized = image
    else:
        height = max(1, round(image.height * width / image.width))
        resized = image.resize((width, height), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    resized.save(out, "WEBP", quality=WEBP_QUALITY, method=WEBP_METHOD)
    return out.getvalue()


def _encode(payload: bytes, width: int) -> bytes:
    return _encode_image(_decode_image(payload), width)


def target_widths_for_record(record: Mapping[str, Any]) -> tuple[int, ...]:
    """Return the variant widths worth pre-generating for one raster record."""

    public_path = str(record.get("public_path", ""))
    candidates = (
        SMALL_VARIANT_WIDTHS
        if public_path.startswith(_SMALL_ONLY_PATH_PREFIXES)
        else VARIANT_WIDTHS
    )
    raw_width = record.get("width")
    if isinstance(raw_width, int) and raw_width > 0:
        return tuple(w for w in candidates if w < raw_width)
    return SMALL_VARIANT_WIDTHS


def pregenerate_missing(
    *,
    heartbeat: Callable[[], None] | None = None,
    store: Any | None = None,
) -> dict[str, int]:
    """Ensure published raster records have their WebP variants stored in S3.

    Lists existing variant keys once, then decodes each record with missing
    variants at most once and uploads all missing widths.  Small variants are
    also written into the shared cache so the first edge miss stays sub-10ms.
    """

    active_store = media_store() if store is None else store
    if not (
        hasattr(active_store, "existing_variant_keys") and hasattr(active_store, "put_variant")
    ):
        return {"generated": 0, "skipped": 0, "failed": 0}

    existing = active_store.existing_variant_keys()
    prefix = getattr(active_store, "prefix", "")
    generated = 0
    skipped = 0
    failed = 0

    records = [
        record
        for record in catalogue.media()
        if record.get("content_type") in VARIANT_CONTENT_TYPES
    ]
    for index, record in enumerate(records, start=1):
        if heartbeat is not None and index % 10 == 0:
            heartbeat()
        widths = target_widths_for_record(record)
        if not widths:
            continue
        missing: list[tuple[int, str]] = []
        for width in widths:
            key = variant_object_key(record, width, prefix=prefix)
            if key in existing:
                skipped += 1
            else:
                missing.append((width, key))
        if not missing:
            continue
        try:
            checksum = record_checksum(record)
            image = _decode_image(read_media_object(active_store, record))
        except (MediaStoreError, OSError, ValueError):
            logger.warning(
                "media variant pregeneration skipped unreadable original",
                extra={"public_path": record.get("public_path", "")},
            )
            failed += len(missing)
            continue
        for width, key in missing:
            try:
                encoded = _encode_image(image, width)
            except VariantTooWide:
                skipped += 1
                continue
            except (OSError, ValueError):
                failed += 1
                continue
            if active_store.put_variant(
                key,
                encoded,
                content_type="image/webp",
                cache_control=VARIANT_CACHE_CONTROL,
            ):
                existing.add(key)
                generated += 1
                if width in SMALL_VARIANT_WIDTHS:
                    _shared_cache_set(checksum, width, encoded)
            else:
                failed += 1

    logger.info(
        "media variants pregeneration complete",
        extra={"generated": generated, "skipped": skipped, "failed": failed},
    )
    return {"generated": generated, "skipped": skipped, "failed": failed}
