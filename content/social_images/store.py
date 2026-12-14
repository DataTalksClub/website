"""Lazy generation and two-tier caching for in-app social card PNGs.

Pictures are kept in ``content.SocialImage`` (bytes in the database, like the
event banners and ``PodcastEpisodePicture``), keyed by the card's digest.  The
edge (CloudFront) and browsers keep a served picture for a year, since its URL
changes whenever its content does; the table is what survives a deploy, so a
picture is drawn once per content change rather than once per process.

Warm origin hits avoid database reads and sequential Redis round trips via a
two-tier cache:

* Tier 1: byte-bounded per-process LRU for ``digest -> (png, render_ms)`` plus
  a TTL-bounded per-process LRU for ``(kind, key) -> current_digest``.
* Tier 2: shared ``CACHES["default"]`` (Redis in production), allowing cold
  workers to validate ``(kind, key) -> current_digest`` and fetch ``digest``
  bytes together in a single ``get_many`` (1 Redis round trip, 0 SQL).
"""

from __future__ import annotations

import hashlib
import logging
import threading
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic as _monotonic
from typing import Any

from django.core.cache import caches
from django.db import IntegrityError, transaction
from django.db.models import Model
from django.utils import timezone

from core.shared_public_cache import CONTENT_VALUE_TTL_SECONDS
from core.ttl_cache import _matches_model, _registered_caches, _registry_lock

from . import cards as _cards_module
from .cards import HEIGHT, PERSON_TEMPLATE_VERSION, WIDTH, SocialCard
from .render import render_png
from .subjects import KINDS, all_subjects, card_for, page_card

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class StoredImage:
    png: bytes
    digest: str
    render_ms: int
    created: bool


@dataclass(frozen=True, slots=True)
class ResolvedSocialImage:
    current_digest: str
    stored: StoredImage | None = None


_PNG_CACHE_PREFIX = "social-image:v2"
_SUBJECT_DIGEST_PREFIX = "social-digest:v2"
_GENERATION_TTL_SECONDS = 7 * 24 * 3600

_PNG_LRU_MAX_ENTRIES = 128
_PNG_LRU_MAX_BYTES = 16 * 1024 * 1024
_SUBJECT_DIGEST_LRU_MAX_ENTRIES = 2048
_SUBJECT_DIGEST_LOCAL_TTL_SECONDS = 300.0
_KNOWN_SHARED_KEYS_MAX = 4096

_GROUP_BY_KIND: dict[str, str] = {
    "event": "event",
    "series": "event",
    "course": "course",
    "article": "content",
    "podcast": "content",
    "person": "content",
}

_GROUP_INVALIDATION_LABELS: dict[str, frozenset[str]] = {
    "event": frozenset(
        {
            "events.event",
            "events.eventseries",
            "events.host",
            "events.eventhost",
            "content.eventsource",
            "content.eventmergedidentity",
            "content.synceddocument",
            "cb_content_sync.contentsource",
        }
    ),
    "course": frozenset(
        {
            "courses.course",
            "courses.cohort",
            "content.synceddocument",
            "cb_content_sync.contentsource",
        }
    ),
    "content": frozenset(
        {
            "content.synceddocument",
            "cb_content_sync.contentsource",
        }
    ),
}

_cache_lock = threading.Lock()
_png_lru: OrderedDict[str, tuple[bytes, int]] = OrderedDict()
_png_lru_bytes = 0
_subject_digest_lru: OrderedDict[tuple[str, str, str, str], tuple[float, str]] = OrderedDict()
_known_shared_png_keys: set[str] = set()


def _shared_backend() -> Any:
    return caches["default"]


def _template_version_for_kind(kind: str) -> str:
    if kind == "person":
        return PERSON_TEMPLATE_VERSION
    return _cards_module.TEMPLATE_VERSION


def _bucket_for_kind(kind: str) -> str:
    return timezone.localdate().isoformat() if kind == "course" else ""


def _png_cache_key(digest: str) -> str:
    return f"{_PNG_CACHE_PREFIX}:{digest}"


def _subject_generation_key(group: str) -> str:
    return f"{_SUBJECT_DIGEST_PREFIX}:gen:{group}"


def _subject_cache_key(kind: str, key: str, *, template_version: str, bucket: str) -> str:
    key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
    return f"{_SUBJECT_DIGEST_PREFIX}:{template_version}:{kind}:{bucket}:{key_hash}"


def clear_local_social_image_cache() -> None:
    """Drop process-local PNG and subject-digest LRU caches without touching Redis."""

    global _png_lru_bytes
    with _cache_lock:
        _png_lru.clear()
        _png_lru_bytes = 0
        _subject_digest_lru.clear()


def clear_social_image_cache(*, shared: bool = True) -> None:
    """Drop cached social PNGs and subject digests from this process (and shared cache)."""

    global _png_lru_bytes
    with _cache_lock:
        _png_lru.clear()
        _png_lru_bytes = 0
        _subject_digest_lru.clear()
        png_keys = tuple(_known_shared_png_keys) if shared else ()
        if shared:
            _known_shared_png_keys.clear()
    if not shared:
        return
    backend = _shared_backend()
    if png_keys:
        try:
            backend.delete_many(list(png_keys))
        except Exception:
            pass
    for group in _GROUP_INVALIDATION_LABELS:
        try:
            backend.set(_subject_generation_key(group), uuid.uuid4().hex, _GENERATION_TTL_SECONDS)
        except Exception:
            pass


def _local_png_get(digest: str) -> tuple[bytes, int] | None:
    with _cache_lock:
        entry = _png_lru.get(digest)
        if entry is not None:
            _png_lru.move_to_end(digest)
        return entry


def _local_png_put(digest: str, png: bytes, render_ms: int) -> None:
    global _png_lru_bytes
    with _cache_lock:
        previous = _png_lru.pop(digest, None)
        if previous is not None:
            _png_lru_bytes -= len(previous[0])
        _png_lru[digest] = (png, int(render_ms))
        _png_lru_bytes += len(png)
        while len(_png_lru) > _PNG_LRU_MAX_ENTRIES or (
            _png_lru_bytes > _PNG_LRU_MAX_BYTES and len(_png_lru) > 1
        ):
            _, evicted = _png_lru.popitem(last=False)
            _png_lru_bytes -= len(evicted[0])


def _evict_digests(digests: list[str] | tuple[str, ...]) -> None:
    global _png_lru_bytes
    if not digests:
        return
    shared_keys = [_png_cache_key(digest) for digest in digests]
    with _cache_lock:
        for digest in digests:
            removed = _png_lru.pop(digest, None)
            if removed is not None:
                _png_lru_bytes -= len(removed[0])
        _known_shared_png_keys.difference_update(shared_keys)
    try:
        _shared_backend().delete_many(shared_keys)
    except Exception:
        pass


def _local_subject_digest_get(
    kind: str, key: str, *, template_version: str, bucket: str
) -> str | None:
    lru_key = (kind, key, template_version, bucket)
    now = _monotonic()
    with _cache_lock:
        entry = _subject_digest_lru.get(lru_key)
        if entry is None:
            return None
        expires_at, digest = entry
        if now >= expires_at:
            _subject_digest_lru.pop(lru_key, None)
            return None
        _subject_digest_lru.move_to_end(lru_key)
        return digest


def _local_subject_digest_put(
    kind: str, key: str, digest: str, *, template_version: str, bucket: str
) -> None:
    if not digest:
        return
    lru_key = (kind, key, template_version, bucket)
    expires_at = _monotonic() + _SUBJECT_DIGEST_LOCAL_TTL_SECONDS
    with _cache_lock:
        _subject_digest_lru.pop(lru_key, None)
        _subject_digest_lru[lru_key] = (expires_at, digest)
        while len(_subject_digest_lru) > _SUBJECT_DIGEST_LRU_MAX_ENTRIES:
            _subject_digest_lru.popitem(last=False)


def _evict_subject_digest(kind: str, key: str) -> None:
    if kind == "page":
        return
    template_version = _template_version_for_kind(kind)
    bucket = _bucket_for_kind(kind)
    with _cache_lock:
        _subject_digest_lru.pop((kind, key, template_version, bucket), None)
    try:
        _shared_backend().delete(
            _subject_cache_key(kind, key, template_version=template_version, bucket=bucket)
        )
    except Exception:
        pass


def _invalidate_group(group: str) -> None:
    with _cache_lock:
        stale_keys = [
            lru_key for lru_key in _subject_digest_lru if _GROUP_BY_KIND.get(lru_key[0]) == group
        ]
        for lru_key in stale_keys:
            _subject_digest_lru.pop(lru_key, None)
    try:
        _shared_backend().set(
            _subject_generation_key(group), uuid.uuid4().hex, _GENERATION_TTL_SECONDS
        )
    except Exception:
        pass


class _GroupInvalidator:
    def __init__(self, group: str, labels: frozenset[str]) -> None:
        self._group = group
        self._labels = labels

    def clear(self) -> None:
        with _cache_lock:
            stale_keys = [
                lru_key
                for lru_key in _subject_digest_lru
                if _GROUP_BY_KIND.get(lru_key[0]) == self._group
            ]
            for lru_key in stale_keys:
                _subject_digest_lru.pop(lru_key, None)

    def matches_model(self, sender: type[Model]) -> bool:
        return _matches_model(sender, self._labels, frozenset())

    def invalidate_for_write(self) -> None:
        _invalidate_group(self._group)
        try:
            transaction.on_commit(lambda: _invalidate_group(self._group))
        except Exception:
            pass


class _SocialImageTestCleaner:
    @staticmethod
    def clear() -> None:
        clear_social_image_cache(shared=True)

    @staticmethod
    def matches_model(sender: type[Model]) -> bool:
        del sender
        return False

    @staticmethod
    def invalidate_for_write() -> None:
        clear_local_social_image_cache()


with _registry_lock:
    for _group_name, _group_labels in _GROUP_INVALIDATION_LABELS.items():
        _registered_caches.append(_GroupInvalidator(_group_name, _group_labels))
    _registered_caches.append(_SocialImageTestCleaner())


def _cache_stored_png(digest: str, png: bytes, render_ms: int) -> None:
    _local_png_put(digest, png, render_ms)
    shared_key = _png_cache_key(digest)
    with _cache_lock:
        if len(_known_shared_png_keys) < _KNOWN_SHARED_KEYS_MAX:
            _known_shared_png_keys.add(shared_key)
    try:
        _shared_backend().set(shared_key, (png, int(render_ms)), CONTENT_VALUE_TTL_SECONDS)
    except Exception:
        logger.debug("social image cache write failed for digest %s", digest, exc_info=True)


def _cache_subject_digest(
    kind: str,
    key: str,
    digest: str,
    *,
    generation: str | None = None,
) -> None:
    if kind == "page" or kind not in _GROUP_BY_KIND or not digest:
        return
    group = _GROUP_BY_KIND[kind]
    template_version = _template_version_for_kind(kind)
    bucket = _bucket_for_kind(kind)
    _local_subject_digest_put(kind, key, digest, template_version=template_version, bucket=bucket)
    backend = _shared_backend()
    try:
        resolved_gen = (
            str(backend.get(_subject_generation_key(group)) or "")
            if generation is None
            else generation
        )
        backend.set(
            _subject_cache_key(kind, key, template_version=template_version, bucket=bucket),
            (resolved_gen, digest),
            CONTENT_VALUE_TTL_SECONDS,
        )
    except Exception:
        logger.debug("social subject digest cache write failed for %s:%s", kind, key, exc_info=True)


def get_or_compute_subject_digest(kind: str, key: str) -> str | None:
    """Return the current card digest for ``(kind, key)`` via two-tier cache, or ``None``."""

    if kind not in KINDS:
        return None
    if kind == "page":
        page = page_card(key)
        return page.digest() if page is not None else None

    template_version = _template_version_for_kind(kind)
    bucket = _bucket_for_kind(kind)
    cached = _local_subject_digest_get(kind, key, template_version=template_version, bucket=bucket)
    if cached is not None:
        return cached

    group = _GROUP_BY_KIND[kind]
    gen_key = _subject_generation_key(group)
    subj_key = _subject_cache_key(kind, key, template_version=template_version, bucket=bucket)
    generation = ""
    try:
        found = _shared_backend().get_many([gen_key, subj_key])
        generation = str(found.get(gen_key) or "")
        entry = found.get(subj_key)
        if (
            isinstance(entry, tuple)
            and len(entry) == 2
            and entry[0] == generation
            and isinstance(entry[1], str)
            and entry[1]
        ):
            _local_subject_digest_put(
                kind, key, entry[1], template_version=template_version, bucket=bucket
            )
            return entry[1]
    except Exception:
        generation = ""

    card = card_for(kind, key)
    if card is None:
        return None
    digest = card.digest()
    _cache_subject_digest(kind, key, digest, generation=generation)
    return digest


def get_stored_by_digest(digest: str) -> StoredImage | None:
    """Return an already-stored picture for ``digest`` from LRU, Redis, or DB, else ``None``."""

    local = _local_png_get(digest)
    if local is not None:
        return StoredImage(local[0], digest, local[1], created=False)

    try:
        cached = _shared_backend().get(_png_cache_key(digest))
    except Exception:
        cached = None
    if isinstance(cached, tuple) and len(cached) == 2 and isinstance(cached[0], bytes):
        render_ms = int(cached[1])
        _local_png_put(digest, cached[0], render_ms)
        return StoredImage(cached[0], digest, render_ms, created=False)

    from content.models import SocialImage

    row = SocialImage.objects.filter(digest=digest).only("image", "render_ms").first()
    if row is None:
        return None
    png = bytes(row.image)
    _cache_stored_png(digest, png, row.render_ms)
    return StoredImage(png, digest, row.render_ms, created=False)


def resolve_social_image_request(
    kind: str,
    key: str,
    digest: str,
    *,
    want_body: bool = True,
) -> ResolvedSocialImage | None:
    """Validate ``(kind, key, digest)`` and load PNG bytes in <=1 shared-cache round trip.

    Returns ``None`` when the subject does not exist (404).  When ``current_digest``
    differs from ``digest``, returns ``ResolvedSocialImage(current_digest=...)``
    with ``stored=None`` so the view can redirect.
    """

    if kind not in KINDS:
        return None

    template_version = _template_version_for_kind(kind)
    bucket = _bucket_for_kind(kind)
    if kind == "page":
        page = page_card(key)
        if page is None:
            return None
        current_digest: str | None = page.digest()
    else:
        current_digest = _local_subject_digest_get(
            kind, key, template_version=template_version, bucket=bucket
        )

    if current_digest is not None and current_digest != digest:
        return ResolvedSocialImage(current_digest=current_digest)
    if current_digest == digest and not want_body:
        return ResolvedSocialImage(current_digest=digest)

    local_png = _local_png_get(digest) if want_body else None
    if current_digest == digest and local_png is not None:
        return ResolvedSocialImage(
            current_digest=digest,
            stored=StoredImage(local_png[0], digest, local_png[1], created=False),
        )

    # Tier 2 lookup: combine subject generation, subject digest, and PNG bytes
    # into a single shared-cache request (1 GET or 1 MGET round trip).
    gen_key = ""
    subj_key = ""
    png_key = ""
    fetch_keys: list[str] = []
    if current_digest is None:
        group = _GROUP_BY_KIND[kind]
        gen_key = _subject_generation_key(group)
        subj_key = _subject_cache_key(kind, key, template_version=template_version, bucket=bucket)
        fetch_keys.extend((gen_key, subj_key))
    if want_body and local_png is None:
        png_key = _png_cache_key(digest)
        fetch_keys.append(png_key)

    generation = ""
    if fetch_keys:
        backend = _shared_backend()
        try:
            if len(fetch_keys) == 1:
                single_val = backend.get(fetch_keys[0])
                found = {fetch_keys[0]: single_val} if single_val is not None else {}
            else:
                found = backend.get_many(fetch_keys)
        except Exception:
            found = {}

        if png_key:
            raw_png = found.get(png_key)
            if isinstance(raw_png, tuple) and len(raw_png) == 2 and isinstance(raw_png[0], bytes):
                local_png = (raw_png[0], int(raw_png[1]))
                _local_png_put(digest, local_png[0], local_png[1])

        if subj_key:
            generation = str(found.get(gen_key) or "")
            raw_subj = found.get(subj_key)
            if (
                isinstance(raw_subj, tuple)
                and len(raw_subj) == 2
                and raw_subj[0] == generation
                and isinstance(raw_subj[1], str)
                and raw_subj[1]
            ):
                current_digest = raw_subj[1]
                _local_subject_digest_put(
                    kind, key, current_digest, template_version=template_version, bucket=bucket
                )

    if current_digest is not None:
        if current_digest != digest:
            return ResolvedSocialImage(current_digest=current_digest)
        if not want_body:
            return ResolvedSocialImage(current_digest=digest)
        if local_png is not None:
            return ResolvedSocialImage(
                current_digest=digest,
                stored=StoredImage(local_png[0], digest, local_png[1], created=False),
            )

    built_card: SocialCard | None = None
    if current_digest is None:
        built_card = card_for(kind, key)
        if built_card is None:
            return None
        current_digest = built_card.digest()
        _cache_subject_digest(kind, key, current_digest, generation=generation)
        if current_digest != digest:
            return ResolvedSocialImage(current_digest=current_digest)
        if not want_body:
            return ResolvedSocialImage(current_digest=digest)
        if local_png is not None:
            return ResolvedSocialImage(
                current_digest=digest,
                stored=StoredImage(local_png[0], digest, local_png[1], created=False),
            )

    from content.models import SocialImage

    row = SocialImage.objects.filter(digest=digest).only("image", "render_ms").first()
    if row is not None:
        png = bytes(row.image)
        _cache_stored_png(digest, png, row.render_ms)
        return ResolvedSocialImage(
            current_digest=digest,
            stored=StoredImage(png, digest, row.render_ms, created=False),
        )

    card = built_card if built_card is not None else card_for(kind, key)
    if card is None:
        return None
    stored = _store(kind, key, card, digest)
    return ResolvedSocialImage(current_digest=digest, stored=stored)


def get_stored_by_subject(
    kind: str,
    key: str,
    *,
    template_version: str | None = None,
) -> StoredImage | None:
    """Return the latest stored picture for ``(kind, key)`` from DB, else ``None``.

    Populates the digest-keyed cache on hit so repeat requests serve directly
    from memory/Redis without hitting Postgres.
    """

    from content.models import SocialImage

    qs = SocialImage.objects.filter(subject_kind=kind, subject_key=key)
    if template_version is not None:
        qs = qs.filter(template_version=template_version)
    row = qs.only("digest", "image", "render_ms").order_by("-created_at").first()
    if row is None:
        return None
    png = bytes(row.image)
    _cache_stored_png(row.digest, png, row.render_ms)
    return StoredImage(png, row.digest, row.render_ms, created=False)


def get_or_render(kind: str, key: str, card: SocialCard) -> StoredImage:
    """The stored picture of ``card``, rendering and storing it on first use."""

    digest = card.digest()
    stored = get_stored_by_digest(digest)
    if stored is not None:
        return stored
    return _store(kind, key, card, digest)


def _store(kind: str, key: str, card: SocialCard, digest: str) -> StoredImage:
    from content.models import SocialImage

    rendered = render_png(card)
    stale_digests: list[str] = []
    try:
        with transaction.atomic():
            # An older picture of the same subject is no longer named by any page.
            stale_qs = SocialImage.objects.filter(subject_kind=kind, subject_key=key).exclude(
                digest=digest
            )
            stale_digests = list(stale_qs.values_list("digest", flat=True))
            if stale_digests:
                stale_qs.delete()
            SocialImage.objects.update_or_create(
                digest=digest,
                defaults={
                    "subject_kind": kind,
                    "subject_key": key,
                    "template_version": card.template_version,
                    "image": rendered.png,
                    "width": WIDTH,
                    "height": HEIGHT,
                    "render_ms": rendered.render_ms,
                },
            )
    except IntegrityError:
        # A concurrent first request stored the same digest; its bytes are equal.
        logger.info("social image %s:%s stored concurrently", kind, key)
    if stale_digests:
        _evict_digests(stale_digests)
    _cache_stored_png(digest, rendered.png, rendered.render_ms)
    _cache_subject_digest(kind, key, digest)
    logger.info(
        "social image rendered",
        extra={"kind": kind, "key": key, "digest": digest, "render_ms": rendered.render_ms},
    )
    return StoredImage(rendered.png, digest, rendered.render_ms, created=True)


def regenerate(kind: str, key: str) -> StoredImage | None:
    """Drop the subject's stored pictures and render its current card afresh."""

    from content.models import SocialImage

    card = card_for(kind, key)
    old_digests = list(
        SocialImage.objects.filter(subject_kind=kind, subject_key=key).values_list(
            "digest", flat=True
        )
    )
    SocialImage.objects.filter(subject_kind=kind, subject_key=key).delete()
    if old_digests:
        _evict_digests(old_digests)
    _evict_subject_digest(kind, key)
    if card is None:
        return None
    return _store(kind, key, card, card.digest())


def regenerate_missing(*, heartbeat: Callable[[], None] | None = None) -> dict[str, int]:
    """Ensure every published subject has its current digest stored in ``SocialImage``.

    Already-stored digests are skipped in one bulk set lookup so worker runs
    after content sync or event import only rasterize new or changed cards.
    """

    from content.models import SocialImage

    existing_digests = set(SocialImage.objects.values_list("digest", flat=True))
    rendered = 0
    skipped = 0
    for index, (kind, key) in enumerate(all_subjects(), start=1):
        if heartbeat is not None and index % 10 == 0:
            heartbeat()
        card = card_for(kind, key)
        if card is None:
            continue
        digest = card.digest()
        if digest in existing_digests:
            _cache_subject_digest(kind, key, digest)
            skipped += 1
            continue
        _store(kind, key, card, digest)
        existing_digests.add(digest)
        rendered += 1
    logger.info(
        "social images worker sync complete",
        extra={"rendered": rendered, "skipped": skipped},
    )
    return {"rendered": rendered, "skipped": skipped}
