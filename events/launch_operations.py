"""Operator commands and aggregate readback for the existing event launch."""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

from community_base.events.models import Event
from community_base.jobs.models import JobIntent
from community_base.kernel.services import ServiceContext
from community_base.mail.models import EmailDelivery
from django.db import transaction
from django.db.models import Count

from .admin_services import EventAdminError, _resolve_event, launch_event, lock_event_for_launch
from .launch_mail import _latest_launch, launch_available
from .series_mail import _member_key
from .stream_location import youtube_stream_url


def _prepared_url(event: Event) -> str:
    from event_livestream.models import EventLivestream

    # Automation locks its row before the event. Read this snapshot without
    # taking a second lock while the launch command holds the event lock.
    watch = (
        EventLivestream.objects.filter(event=event, prepared_for_start=event.start_datetime)
        .values_list("watch_url", flat=True)
        .first()
    )
    return youtube_stream_url(watch or "")


def _launch_revision(event: Event, latest: JobIntent | None, prepared: str) -> int:
    # A first launch for an already-published Join link may leave the Event
    # row untouched. Fence changes to the batch and prepared link as well.
    data = f"{event.content_id}|{event.updated_at.isoformat()}|{latest and latest.pk}|{prepared}"
    return int.from_bytes(hashlib.sha256(data.encode()).digest()[:16], "big") + 1


def _job_status(job: JobIntent, join: str) -> dict[str, Any]:
    states = dict(
        EmailDelivery.objects.filter(job=job)
        .order_by()
        .values_list("state")
        .annotate(count=Count("pk"))
    )
    counts = {state.value: states.get(state, 0) for state in EmailDelivery.State}
    failed = counts["dead"] + counts["hard_bounced"] + counts["complained"]
    # The batch backend marks accepted members queued. Later Relay
    # projections advance those states through provider delivery or failure.
    relay_accepted = sum(counts.values()) - counts["pending"] - counts["suppressed"]
    return {
        "id": str(job.pk),
        "status": job.status,
        "attempts": job.attempts,
        "last_error_code": job.last_error or None,
        "matches_current_join": bool(join) and job.payload.get("stream_ref") == _member_key(join),
        "relay_accepted": relay_accepted,
        "delivery_failed": failed,
        "delivery_states": counts,
    }


@transaction.atomic
def read_launch_status(event_id: uuid.UUID | str | int) -> dict[str, Any]:
    # Read from the primary so a just-enqueued job and its revision are visible.
    event = _resolve_event(event_id)
    latest = _latest_launch(event.pk)
    prepared = _prepared_url(event)
    join = youtube_stream_url(event.location) if event.platform == "custom" else ""
    return {
        "launch": {
            "event": {
                "id": str(event.content_id),
                "public_id": event.public_id,
                "slug": event.slug,
                "start_datetime": event.start_datetime.isoformat(),
            },
            "if_match": f'"rev-{_launch_revision(event, latest, prepared)}"',
            "launch_available": launch_available(event),
            "join_url": join or None,
            "prepared_url": prepared or None,
            "job": _job_status(latest, join) if latest is not None else None,
        }
    }


@transaction.atomic
def launch_event_now(
    payload: dict[str, Any], *, event_id: uuid.UUID, context: ServiceContext
) -> dict[str, Any]:
    event = lock_event_for_launch(event_id)
    latest = _latest_launch(event.pk)
    prepared = _prepared_url(event)
    if payload["revision"] != _launch_revision(event, latest, prepared):
        raise EventAdminError(
            "Launch details changed. Read launch status before trying again.",
            status=409,
            code="revision_conflict",
        )
    stream_url = payload.get("youtube_url", prepared)
    if not stream_url:
        raise EventAdminError(
            "No prepared YouTube link is available. Supply a YouTube video URL.",
            code="prepared_stream_unavailable",
        )
    result = launch_event(
        event.content_id,
        stream_url,
        expected_sequence=event.ics_sequence,
        context=context,
    )
    return {
        "event_id": str(event.content_id),
        "join_url": result.stream_url,
        "job_id": str(result.job_id),
        "enqueued": not result.repeat,
    }
