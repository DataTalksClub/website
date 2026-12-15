"""Operator recovery for expired, never-started isolated rehearsals."""

import uuid
from typing import Any

from django.db import transaction
from django.utils import timezone

from . import dapier
from .models import LivestreamRehearsal
from .rehearsals import (
    REHEARSAL_DURATION,
    RETRY_WINDOW,
    RehearsalError,
    _clear_error,
    _provider_ids,
    rehearsal_ref,
    serialize,
)

State = LivestreamRehearsal.State


def _require_expired_rehearsal(row: LivestreamRehearsal) -> None:
    if (
        row.state != State.FINISHED
        or row.retry_until is not None
        or row.started_at is not None
        or row.live_at is not None
        or row.last_error_code != "meeting_not_started"
        or row.finished_at is None
        or row.finished_at < row.scheduled_start + REHEARSAL_DURATION
    ):
        raise RehearsalError("Only a rehearsal that expired waiting for its host can be retried.")
    if not (
        row.privacy == row.provider_privacy == "unlisted"
        and row.provider_ready
        and row.zoom_livestream_configured
        and row.prepared_at
        and row.prepared_for_start == row.scheduled_start
        and all(_provider_ids(row).values())
        and row.thumbnail_broadcast_id == row.broadcast_id
        and row.thumbnail_sha256
        and row.thumbnail_set_at
        and not row.thumbnail_error
        and row.watch_url
    ):
        raise RehearsalError("The original Unlisted rehearsal preparation is incomplete.")


@transaction.atomic
def retry_rehearsal(rehearsal_id: uuid.UUID, *, open_window: bool) -> dict[str, Any]:
    row = LivestreamRehearsal.objects.select_for_update().filter(pk=rehearsal_id).first()
    if row is None:
        raise RehearsalError("Unknown isolated rehearsal.")
    _require_expired_rehearsal(row)

    ids = _provider_ids(row)
    verified = dapier.call("retry-check", {"event_ref": rehearsal_ref(row), **ids})
    expected = {
        **ids,
        "watch_url": row.watch_url,
        "privacy": "unlisted",
        "life_cycle_status": "ready",
        "meeting_status": "waiting",
    }
    if verified.get("started") is not False or any(
        verified.get(key) != value for key, value in expected.items()
    ):
        raise RehearsalError(
            "The provider did not confirm the original idle Zoom and YouTube setup."
        )

    if open_window:
        row.original_finished_at = row.finished_at
        row.finished_at = None
        row.retry_until = timezone.now() + RETRY_WINDOW
        row.state = State.PREPARED
        _clear_error(row)
        row.save(
            update_fields=[
                "original_finished_at",
                "finished_at",
                "retry_until",
                "state",
                "attempts",
                "next_attempt_at",
                "last_error_code",
                "last_error_message",
                "last_error_at",
                "updated_at",
            ]
        )
    rehearsal = serialize(row)
    return {
        "rehearsal": {
            key: rehearsal[key]
            for key in (
                "id",
                "state",
                "zoom_meeting_id",
                "watch_url",
                "thumbnail",
                "scheduled_start",
                "prepared_at",
                "started_at",
                "live_at",
                "finished_at",
                "original_finished_at",
                "retry_until",
            )
        },
        "provider_readback": {
            "zoom_meeting_status": "waiting",
            "youtube_life_cycle_status": "ready",
            "privacy": "unlisted",
            "original_binding_verified": True,
        },
    }
