"""Lazy generation: the first request for a card renders it; later ones read it.

Pictures are kept in ``content.SocialImage`` (bytes in the database, like the
event banners and ``PodcastEpisodePicture``), keyed by the card's digest.  The
edge (CloudFront) and browsers keep a served picture for a year, since its URL
changes whenever its content does; the table is what survives a deploy, so a
picture is drawn once per content change rather than once per process.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

from django.db import IntegrityError, transaction

from .cards import HEIGHT, WIDTH, SocialCard
from .render import render_png
from .subjects import all_subjects, card_for

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class StoredImage:
    png: bytes
    digest: str
    render_ms: int
    created: bool


_PNG_CACHE_PREFIX = "social-image:v1"


def _png_cache_key(digest: str) -> str:
    return f"{_PNG_CACHE_PREFIX}:{digest}"


def _png_cache_backend():
    from django.conf import settings

    if not getattr(settings, "ANONYMOUS_PAGE_CACHE_ENABLED", False):
        return None
    from core.page_cache import _backend

    return _backend()


def _cache_stored_png(digest: str, png: bytes, render_ms: int) -> None:
    backend = _png_cache_backend()
    if backend is None:
        return
    from core.shared_public_cache import CONTENT_VALUE_TTL_SECONDS

    try:
        backend.set(_png_cache_key(digest), (png, render_ms), CONTENT_VALUE_TTL_SECONDS)
    except Exception:
        logger.debug("social image cache write failed for digest %s", digest, exc_info=True)


def get_stored_by_digest(digest: str) -> StoredImage | None:
    """Return an already-stored picture for ``digest`` from cache or DB, else ``None``."""

    backend = _png_cache_backend()
    if backend is not None:
        try:
            cached = backend.get(_png_cache_key(digest))
        except Exception:
            cached = None
        if isinstance(cached, tuple) and len(cached) == 2 and isinstance(cached[0], bytes):
            return StoredImage(cached[0], digest, int(cached[1]), created=False)

    from content.models import SocialImage

    row = SocialImage.objects.filter(digest=digest).only("image", "render_ms").first()
    if row is None:
        return None
    png = bytes(row.image)
    _cache_stored_png(digest, png, row.render_ms)
    return StoredImage(png, digest, row.render_ms, created=False)


def get_stored_by_subject(
    kind: str,
    key: str,
    *,
    template_version: str | None = None,
) -> StoredImage | None:
    """Return the latest stored picture for ``(kind, key)`` from DB, else ``None``.

    Populates the digest-keyed cache on hit so repeat requests serve directly
    from Redis without hitting Postgres.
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
        backend = _png_cache_backend()
        if backend is not None:
            for old_digest in stale_digests:
                try:
                    backend.delete(_png_cache_key(old_digest))
                except Exception:
                    pass
    _cache_stored_png(digest, rendered.png, rendered.render_ms)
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
    backend = _png_cache_backend()
    if backend is not None:
        for old_digest in old_digests:
            try:
                backend.delete(_png_cache_key(old_digest))
            except Exception:
                pass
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
