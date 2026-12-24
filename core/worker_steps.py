"""Leave a durable record when a step of the worker loop itself fails.

The worker loop runs two steps that create no job of their own: recovering
launch jobs an older worker did not know, and queueing the due fires of the
worker-local schedules (``core.worker_schedules``).  When one raised, the only
trace was one log line with the exception class, the heartbeat stayed fresh
(it is touched before the step) and nothing counted it: every schedule could
stop, the health jobs among them, with no notice
(``_docs/audits/2026-12-24-fable-deep-audit.md``, section 5 finding 2).

A failure is now a ``dead`` ``JobIntent`` under the handler
``worker.<step>``, which the hourly dead-work notice counts like any other
dead job (``core.dead_work``; the host mails it through SES, not through the
worker).  The row's payload holds the error: its class, its message, the frame
locations, the schedule it concerns and how often it repeated.  One row covers
``BUCKET_MINUTES`` of one step, so a step that fails on every ten-second tick
writes six rows an hour, enough for the hourly notice, not 360.

These rows are records, never work: no handler is registered for them and
nothing retries them.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime

from django.db import transaction
from django.utils import timezone

from core.safe_logging import safe_traceback

logger = logging.getLogger(__name__)

HANDLER_PREFIX = "worker."
BUCKET_MINUTES = 10
MAX_MESSAGE = 2000
_ADDRESS = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_KEY_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def error_text(error: BaseException) -> str:
    """The exception's message with email addresses masked, bounded."""

    return _ADDRESS.sub("[address]", str(error))[:MAX_MESSAGE]


def record_step_failure(
    step: str, error: BaseException, *, schedule: str = "", now: datetime | None = None
) -> None:
    """Store ``error`` for ``step`` as a dead job; never raise.

    The loop must keep polling whatever happens here, so a record that cannot
    be written (the database is the thing that failed) is logged instead.
    """

    exception_type = type(error).__name__
    frames = safe_traceback((type(error), error, error.__traceback__))
    logger.error(
        "worker %s failed (%s); retry next poll",
        step,
        exception_type,
        extra={"exception_type": exception_type, "schedule": schedule, "traceback": frames},
    )
    try:
        _store(step, error, schedule, frames, now or timezone.now())
    except Exception as store_error:
        logger.error(
            "worker %s failure could not be recorded (%s)",
            step,
            type(store_error).__name__,
            extra={"exception_type": type(store_error).__name__},
        )


def _store(step: str, error: BaseException, schedule: str, frames: list, now: datetime) -> None:
    from community_base.jobs.dispatch import hash_key, hash_payload
    from community_base.jobs.models import JobIntent

    bucket = now.replace(minute=now.minute - now.minute % BUCKET_MINUTES, second=0, microsecond=0)
    parts = ["worker-step-failed", step, schedule, f"{bucket:%Y%m%dT%H%M}Z"]
    key = ":".join(_KEY_UNSAFE.sub("-", part) for part in parts if part)[:200]
    payload = {
        "step": step,
        "schedule": schedule,
        "error_type": type(error).__name__,
        "error": error_text(error),
        "traceback": frames,
        "failures": 1,
        "first_failed_at": now.isoformat(),
        "last_failed_at": now.isoformat(),
    }
    with transaction.atomic():
        # One worker loop writes these; a lost count between two workers is harmless.
        row = JobIntent.objects.filter(key_hash=hash_key(key)).first()
        if row is not None:
            payload["failures"] = int(row.payload.get("failures", 1)) + 1
            payload["first_failed_at"] = row.payload.get(
                "first_failed_at", payload["first_failed_at"]
            )
            row.payload = payload
            row.payload_hash = hash_payload(payload)
            row.last_error = type(error).__name__[:128]
            row.save(update_fields=("payload", "payload_hash", "last_error", "updated_at"))
            return
        JobIntent.objects.create(
            handler=f"{HANDLER_PREFIX}{step}"[:128],
            key_hash=hash_key(key),
            payload=payload,
            payload_hash=hash_payload(payload),
            status=JobIntent.Status.DEAD,
            attempts=1,
            max_attempts=1,
            available_at=now,
            last_error=type(error).__name__[:128],
        )
