"""Serving for managed shared-curriculum lesson assets and WebP variants.

The schema-2 importer stores every current relative image and declared code
file in managed storage with a database row and a content-addressed public
path (``/course-assets/lessons/<lesson-id>/<checksum>/<filename>``).  This
module resolves requests through that database row and the managed store only
-- never a GitHub URL and never a request-time fetch.  The checksum segment
makes a path immutable: a source edit imports under a new checksum and the
old path keeps serving the bytes it always served, so the response is
publicly cacheable forever.

Raster lesson images (PNG, JPEG, WebP) also have responsive WebP variants
served under ``/images/_course/<width>/<lesson-id>/<checksum>/<filename>.webp``
so CloudFront's ``/images/*`` static-asset cache behavior caches them at the
edge for all viewers (including signed-in learners) and browsers fetch right-
sized WebP instead of full-resolution originals.
"""

from __future__ import annotations

import hashlib
import io
import logging
import re
import threading
from collections import OrderedDict
from time import monotonic as _monotonic
from typing import Any

from django.core.cache import caches
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import Model
from django.db.models.signals import post_delete, post_save
from django.http import (
    FileResponse,
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBase,
    HttpResponseNotModified,
)
from django.shortcuts import get_object_or_404
from django.utils.http import parse_etags
from django.views.decorators.http import require_safe
from PIL import Image, ImageOps, UnidentifiedImageError

from core.middleware import mark_cookie_independent
from core.ttl_cache import _registered_caches, _registry_lock
from courses.models import SharedCurriculumAsset

logger = logging.getLogger(__name__)

#: Same shape the renderer allowlist admits for ``img[src]``; anything else
#: was never a valid managed reference.
_ASSET_PATH_RE = re.compile(
    r"^/course-assets/lessons/"
    r"[0-9a-f-]{36}/[0-9a-f]{64}/[A-Za-z0-9][A-Za-z0-9._-]*$"
)

#: Responsive widths offered for lesson images (matching prose article figures).
COURSE_ASSET_VARIANT_WIDTHS: tuple[int, ...] = (480, 800, 1200, 1600)
COURSE_ASSET_DEFAULT_VARIANT_WIDTH = 1200
COURSE_ASSET_VARIANT_URL_PREFIX = "/images/_course/"
COURSE_ASSET_VARIANT_STORAGE_PREFIX = "shared-lesson-variants"
COURSE_ASSET_CACHE_CONTROL = "public, max-age=31536000, immutable"

_RASTER_CONTENT_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})
_WEBP_QUALITY = 82
#: Method 2 is ~3x faster than method 4 on cold encodes with negligible size delta.
_WEBP_METHOD = 2

_VARIANT_CACHE_ENTRIES = 512
_VARIANT_CACHE_MAX_BYTES = 16 * 1024 * 1024
_VARIANT_LOCAL_TTL_SECONDS = 300.0
_VARIANT_SHARED_TTL_SECONDS = 86400
_VARIANT_SHARED_KEY_PREFIX = "course_asset_variant:v1:"
_KNOWN_SHARED_KEYS_MAX = 4096
_variant_cache: OrderedDict[tuple[str, int], tuple[float, bytes]] = OrderedDict()
_variant_cache_bytes = 0
_known_shared_keys: set[str] = set()
_variant_cache_lock = threading.Lock()


def course_asset_variant_url(lesson_id: str, checksum: str, filename: str, width: int) -> str:
    """Return the content-addressed WebP variant URL for one course lesson image."""

    return f"{COURSE_ASSET_VARIANT_URL_PREFIX}{width}/{lesson_id}/{checksum}/{filename}.webp"


def clear_local_variant_cache() -> None:
    """Drop process-local cached course-asset WebP variants without clearing Redis."""

    global _variant_cache_bytes
    with _variant_cache_lock:
        _variant_cache.clear()
        _variant_cache_bytes = 0


def clear_variant_cache(*, shared: bool = True) -> None:
    """Drop cached course-asset WebP variants from this process and optionally shared cache."""

    global _variant_cache_bytes
    with _variant_cache_lock:
        _variant_cache.clear()
        _variant_cache_bytes = 0
        shared_keys = tuple(_known_shared_keys) if shared else ()
        if shared:
            _known_shared_keys.clear()
    if shared_keys:
        try:
            caches["default"].delete_many(list(shared_keys))
        except Exception:
            pass


def _variant_shared_key(public_path: str, width: int) -> str:
    digest = hashlib.sha256(f"{public_path}:{width}".encode()).hexdigest()[:32]
    return f"{_VARIANT_SHARED_KEY_PREFIX}{digest}"


def _variant_shared_get(public_path: str, width: int) -> bytes | None:
    try:
        cached = caches["default"].get(_variant_shared_key(public_path, width))
    except Exception:
        return None
    return cached if isinstance(cached, bytes) and cached else None


def _variant_shared_put(public_path: str, width: int, payload: bytes) -> None:
    shared_key = _variant_shared_key(public_path, width)
    with _variant_cache_lock:
        if len(_known_shared_keys) < _KNOWN_SHARED_KEYS_MAX:
            _known_shared_keys.add(shared_key)
    try:
        caches["default"].set(shared_key, payload, timeout=_VARIANT_SHARED_TTL_SECONDS)
    except Exception:
        return


def _variant_cache_get(key: tuple[str, int]) -> bytes | None:
    now = _monotonic()
    with _variant_cache_lock:
        entry = _variant_cache.get(key)
        if entry is None:
            return None
        expires_at, payload = entry
        if now >= expires_at:
            global _variant_cache_bytes
            _variant_cache.pop(key, None)
            _variant_cache_bytes -= len(payload)
            return None
        _variant_cache.move_to_end(key)
        return payload


def _variant_cache_put(key: tuple[str, int], payload: bytes) -> None:
    global _variant_cache_bytes
    expires_at = _monotonic() + _VARIANT_LOCAL_TTL_SECONDS
    with _variant_cache_lock:
        previous = _variant_cache.pop(key, None)
        if previous is not None:
            _variant_cache_bytes -= len(previous[1])
        _variant_cache[key] = (expires_at, payload)
        _variant_cache_bytes += len(payload)
        while len(_variant_cache) > _VARIANT_CACHE_ENTRIES or (
            _variant_cache_bytes > _VARIANT_CACHE_MAX_BYTES and len(_variant_cache) > 1
        ):
            _, evicted = _variant_cache.popitem(last=False)
            _variant_cache_bytes -= len(evicted[1])


def _evict_public_path_variants(public_path: str) -> None:
    global _variant_cache_bytes
    if not public_path:
        return
    shared_keys = [_variant_shared_key(public_path, width) for width in COURSE_ASSET_VARIANT_WIDTHS]
    with _variant_cache_lock:
        for width in COURSE_ASSET_VARIANT_WIDTHS:
            removed = _variant_cache.pop((public_path, width), None)
            if removed is not None:
                _variant_cache_bytes -= len(removed[1])
        _known_shared_keys.difference_update(shared_keys)
    try:
        caches["default"].delete_many(shared_keys)
    except Exception:
        pass


def _handle_asset_delete(sender: object, instance: SharedCurriculumAsset, **kwargs: Any) -> None:
    del sender, kwargs
    public_path = getattr(instance, "public_path", "") or ""
    _evict_public_path_variants(public_path)
    try:
        transaction.on_commit(lambda: _evict_public_path_variants(public_path))
    except Exception:
        pass


def _handle_asset_save(
    sender: object, instance: SharedCurriculumAsset, created: bool = False, **kwargs: Any
) -> None:
    del sender, kwargs
    if created:
        return
    public_path = getattr(instance, "public_path", "") or ""
    _evict_public_path_variants(public_path)
    try:
        transaction.on_commit(lambda: _evict_public_path_variants(public_path))
    except Exception:
        pass


post_delete.connect(
    _handle_asset_delete,
    sender=SharedCurriculumAsset,
    dispatch_uid="courses.shared_course_assets.evict_on_delete",
    weak=False,
)
post_save.connect(
    _handle_asset_save,
    sender=SharedCurriculumAsset,
    dispatch_uid="courses.shared_course_assets.evict_on_update",
    weak=False,
)


class _VariantCacheResetHook:
    """Reset process and shared variant caches between Django tests."""

    @staticmethod
    def clear() -> None:
        clear_variant_cache(shared=True)

    @staticmethod
    def matches_model(sender: type[Model]) -> bool:
        del sender
        return False

    @staticmethod
    def invalidate_for_write() -> None:
        clear_local_variant_cache()


with _registry_lock:
    _registered_caches.append(_VariantCacheResetHook())


def _variant_storage_key(checksum: str, width: int) -> str:
    return f"{COURSE_ASSET_VARIANT_STORAGE_PREFIX}/{checksum[:2]}/{checksum}-w{width}.webp"


def _etag_matches(request: HttpRequest, etag: str) -> bool:
    header = request.META.get("HTTP_IF_NONE_MATCH")
    if not header:
        return False
    tags = parse_etags(header)
    return "*" in tags or any(tag.removeprefix("W/") == etag for tag in tags)


def _apply_asset_headers(response: HttpResponseBase, *, etag: str) -> HttpResponseBase:
    response["ETag"] = etag
    # Content-addressed path: the bytes at this path can never change.
    response["Cache-Control"] = COURSE_ASSET_CACHE_CONTROL
    return mark_cookie_independent(response)


def _encode_webp_variant(raw: bytes, width: int) -> bytes:
    with Image.open(io.BytesIO(raw)) as source:
        transposed = ImageOps.exif_transpose(source)
        transposed.load()
        mode = (
            "RGBA" if "A" in transposed.getbands() or "transparency" in transposed.info else "RGB"
        )
        image = transposed.convert(mode)
        if width < image.width:
            height = max(1, round(image.height * width / image.width))
            image = image.resize((width, height), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        image.save(out, "WEBP", quality=_WEBP_QUALITY, method=_WEBP_METHOD)
        return out.getvalue()


def _render_course_asset_variant(
    asset: SharedCurriculumAsset, public_path: str, checksum: str, width: int
) -> bytes:
    key = (public_path, width)
    cached = _variant_cache_get(key)
    if cached is not None:
        return cached

    storage_key = _variant_storage_key(checksum, width)
    # Open directly instead of ``exists()`` first: on the managed object store
    # that is one round trip per cold variant instead of two.
    try:
        with default_storage.open(storage_key, "rb") as handle:
            stored = handle.read()
        if stored:
            _variant_shared_put(public_path, width, stored)
            _variant_cache_put(key, stored)
            return stored
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("Failed reading cached course asset variant %s", storage_key)

    with default_storage.open(asset.storage_key, "rb") as handle:
        raw = handle.read()
    payload = _encode_webp_variant(raw, width)

    try:
        if not default_storage.exists(storage_key):
            default_storage.save(storage_key, ContentFile(payload))
    except OSError:
        logger.warning("Failed writing course asset variant %s", storage_key)

    _variant_shared_put(public_path, width, payload)
    _variant_cache_put(key, payload)
    return payload


def _asset_row(public_path: str) -> SharedCurriculumAsset:
    """The one row behind a public path, reading only what serving needs.

    Serving uses the storage key and content type; the ``lesson`` join the
    view used to select (and every other column) is never drawn.
    """

    return get_object_or_404(
        SharedCurriculumAsset.objects.only("storage_key", "content_type"),
        public_path=public_path,
    )


@require_safe
def shared_course_asset(
    request: HttpRequest, lesson_id: str, checksum: str, filename: str
) -> HttpResponseBase:
    """Serve one managed shared-curriculum asset by its exact public path."""

    public_path = f"/course-assets/lessons/{lesson_id}/{checksum}/{filename}"
    if _ASSET_PATH_RE.fullmatch(public_path) is None:
        raise Http404()
    asset = _asset_row(public_path)
    etag = f'"{checksum}"'
    if _etag_matches(request, etag):
        return _apply_asset_headers(HttpResponseNotModified(), etag=etag)
    response = FileResponse(
        default_storage.open(asset.storage_key, "rb"),
        content_type=asset.content_type or "application/octet-stream",
    )
    return _apply_asset_headers(response, etag=etag)


@require_safe
def shared_course_asset_variant(
    request: HttpRequest, width: str, lesson_id: str, checksum: str, filename: str
) -> HttpResponseBase:
    """Serve a responsive WebP variant of one managed raster lesson image."""

    try:
        target_width = int(width)
    except ValueError:
        raise Http404() from None
    if target_width not in COURSE_ASSET_VARIANT_WIDTHS:
        raise Http404()
    public_path = f"/course-assets/lessons/{lesson_id}/{checksum}/{filename}"
    if _ASSET_PATH_RE.fullmatch(public_path) is None:
        raise Http404()
    etag = f'"{checksum}-w{target_width}"'
    cache_key = (public_path, target_width)
    payload = _variant_cache_get(cache_key)
    if payload is None:
        payload = _variant_shared_get(public_path, target_width)
        if payload is not None:
            _variant_cache_put(cache_key, payload)
    if payload is not None:
        if _etag_matches(request, etag):
            return _apply_asset_headers(HttpResponseNotModified(), etag=etag)
        return _apply_asset_headers(
            HttpResponse(payload, content_type="image/webp"),
            etag=etag,
        )

    asset = _asset_row(public_path)
    if asset.content_type not in _RASTER_CONTENT_TYPES:
        raise Http404()
    if _etag_matches(request, etag):
        return _apply_asset_headers(HttpResponseNotModified(), etag=etag)
    try:
        payload = _render_course_asset_variant(asset, public_path, checksum, target_width)
    except (UnidentifiedImageError, OSError):
        raise Http404() from None
    return _apply_asset_headers(
        HttpResponse(payload, content_type="image/webp"),
        etag=etag,
    )
