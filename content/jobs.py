"""Durable content-release cache invalidation intent.

Positive public edge caching stays disabled (deployed TTLs are pinned to zero),
so the handler validates the durable intent and performs no network call; it
remains the hand-off seam for the cache-provider rollout.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

from community_base.jobs.dispatch import DispatchConflict, dispatch_after_commit
from community_base.jobs.registry import JobContext, JobPayload, register_handler, schedule
from community_base.jobs.runner import PermanentJobError
from django.db import transaction
from django.utils import timezone

CONTENT_RELEASE_INVALIDATION_VERSION = 1
SOCIAL_IMAGES_REGENERATE_HANDLER = "content.social_images.regenerate"
MEDIA_VARIANTS_PREGENERATE_HANDLER = "content.media_variants.pregenerate"
_TRANSITIONS = frozenset({"activation", "rollback"})


def release_invalidation_prefixes(mount_path: str) -> list[str]:
    """Return the reviewed wildcard coverage for one source's transition.

    The source mount covers its details, stable assets, and aliases. The
    site-root prefix stands in for hubs, feeds, and sitemap outputs that render
    any source's content; narrowing it waits for a real dependency graph, since
    an over-broad invalidation is safer than an incomplete one.
    """

    prefixes = [mount_path]
    if mount_path != "/":
        prefixes.append("/")
    return prefixes


def _is_release_uuid(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return False
    return str(parsed) == value


def _is_invalidation_prefix(value: object) -> bool:
    return (
        isinstance(value, str)
        and value.startswith("/")
        and not value.startswith("//")
        and value.endswith("/")
        and "?" not in value
        and "#" not in value
        and all(not character.isspace() and 0x20 <= ord(character) != 0x7F for character in value)
    )


@register_handler("content.release.invalidate")
def invalidate_release_paths(context: JobContext, payload: JobPayload) -> None:
    """Consume one release-transition invalidation intent; no network today."""

    del context
    source_revision = payload.get("source_revision")
    from_release_id = payload.get("from_release_id")
    prefixes = payload.get("path_prefixes")
    if (
        payload.get("version") != CONTENT_RELEASE_INVALIDATION_VERSION
        or payload.get("transition") not in _TRANSITIONS
        or not _is_release_uuid(payload.get("source_id"))
        or not (from_release_id is None or _is_release_uuid(from_release_id))
        or not _is_release_uuid(payload.get("to_release_id"))
        or not isinstance(source_revision, int)
        or isinstance(source_revision, bool)
        or source_revision < 1
        or not isinstance(prefixes, list)
        or not prefixes
        or any(not _is_invalidation_prefix(prefix) for prefix in prefixes)
    ):
        raise PermanentJobError("invalid_release_invalidation_payload")


def enqueue_social_images_regeneration(reason: str, *, key: str | None = None) -> bool:
    """Queue a worker-only social card regeneration job after the current commit.

    Sets ``available_at`` two seconds in the future so ``dispatch_after_commit``
    records the ``JobIntent`` without submitting it to Relay (which would run on
    Gunicorn via ``internal/jobs/run``); ``website-production-worker`` picks it up
    on its next poll.
    """

    dedup_key = key or f"social-images:{reason}:{uuid.uuid4().hex[:12]}"
    available_at = timezone.now() + timedelta(seconds=2)
    try:
        with transaction.atomic():
            _, created = dispatch_after_commit(
                SOCIAL_IMAGES_REGENERATE_HANDLER,
                dedup_key,
                {"reason": reason},
                available_at=available_at,
            )
    except DispatchConflict:
        return False
    return created


@register_handler(SOCIAL_IMAGES_REGENERATE_HANDLER)
def regenerate_social_images_job(context: JobContext, payload: JobPayload) -> None:
    """Pre-generate any missing or outdated social card PNGs in the worker."""

    del context, payload
    from content.social_images.store import regenerate_missing
    from core.worker_healthcheck import touch_worker_heartbeat

    regenerate_missing(heartbeat=touch_worker_heartbeat)


schedule(
    SOCIAL_IMAGES_REGENERATE_HANDLER,
    cron="*/15 * * * *",
    payload={"reason": "schedule"},
    name="content.social-images-regenerate",
)


def enqueue_media_variants_pregeneration(reason: str, *, key: str | None = None) -> bool:
    """Queue a worker-only media variant pre-generation job after the current commit."""

    dedup_key = key or f"media-variants:{reason}:{uuid.uuid4().hex[:12]}"
    available_at = timezone.now() + timedelta(seconds=2)
    try:
        with transaction.atomic():
            _, created = dispatch_after_commit(
                MEDIA_VARIANTS_PREGENERATE_HANDLER,
                dedup_key,
                {"reason": reason},
                available_at=available_at,
            )
    except DispatchConflict:
        return False
    return created


@register_handler(MEDIA_VARIANTS_PREGENERATE_HANDLER)
def pregenerate_media_variants_job(context: JobContext, payload: JobPayload) -> None:
    """Pre-generate any missing WebP media variants in the worker."""

    del context, payload
    from content.media_variants import pregenerate_missing
    from core.worker_healthcheck import touch_worker_heartbeat

    report = pregenerate_missing(heartbeat=touch_worker_heartbeat)
    if report.get("deferred"):
        # The time budget ran out (the first disk-tier backfill): continue soon
        # instead of waiting for the next 15-minute slot.
        enqueue_media_variants_pregeneration("continue")


schedule(
    MEDIA_VARIANTS_PREGENERATE_HANDLER,
    cron="*/15 * * * *",
    payload={"reason": "schedule"},
    name="content.media-variants-pregenerate",
)
