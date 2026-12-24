"""Expire event seats whose email confirmation window has passed.

A seat registered with an unconfirmed address waits in ``pending_verification``
for ``events.registration.EVENT_VERIFICATION_TTL`` (24 hours).  The package
registers ``events.expire_registration_verifications`` to turn such a seat
into ``expired`` afterwards, but production fires only the schedules on the
worker's allowlist (``website.settings.worker``) and that one was never on
it: until 24 Dec 2026 no seat ever expired, and every overdue seat kept
counting against its event's ``max_participants``
(``event_registrants.signup_events.ACTIVE_SEAT_STATUSES``).

This module is the site's schedule for it.  Expiry only moves the status and
the version; it sends no mail.  A confirmation link for an overdue seat was
already refused before (``courses.services.email_verification`` reads
``verification_expires_at``), so the person sees no new failure: they register
again, which reopens the same row.

Two bounds keep a first run from firing blind:

- seats that were already overdue when the schedule was enabled
  (``BACKLOG_BEFORE``; 81 of them in production on 24 Dec 2026) are left
  alone.  The owner releases them with
  ``manage.py expire_event_verifications --backlog --apply``;
- one run expires at most ``BATCH`` seats, oldest first, so a backlog built up
  during a worker outage drains over a few runs instead of one transaction.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from django.db import transaction
from django.utils import timezone

HANDLER = "event_registrants.expire_verifications"
SCHEDULE_NAME = "event_registrants.expire_verifications.every_15_minutes"
#: The package schedule this one replaces; it has no backlog bound.
PACKAGE_SCHEDULE = "events.expire_registration_verifications.every_15_minutes"
#: Seats whose window closed before this instant are the pre-existing backlog.
BACKLOG_BEFORE = datetime(2026, 12, 24, tzinfo=UTC)
BATCH = 200


def overdue_seats(*, now: datetime | None = None, backlog: bool = False):
    """Pending seats past their window: the live ones, or only the backlog."""

    from community_base.events.models import EventRegistration

    seats = EventRegistration.objects.filter(
        status=EventRegistration.Status.PENDING_VERIFICATION,
        verification_expires_at__lte=now or timezone.now(),
    )
    if backlog:
        return seats.filter(verification_expires_at__lt=BACKLOG_BEFORE)
    return seats.filter(verification_expires_at__gte=BACKLOG_BEFORE)


def expire_overdue(
    *, now: datetime | None = None, backlog: bool = False, limit: int | None = BATCH
) -> int:
    """Expire overdue pending seats, oldest first; return how many."""

    from community_base.events.models import EventRegistration

    from core.page_cache import note_model_write

    with transaction.atomic():
        note_model_write(EventRegistration)
        seats = (
            overdue_seats(now=now, backlog=backlog)
            .select_for_update(of=("self",))
            .order_by("verification_expires_at", "pk")
        )
        expired = 0
        for seat in seats[:limit] if limit is not None else seats:
            seat.status = EventRegistration.Status.EXPIRED
            seat.version += 1
            # A per-row save, as in the package: the event caches hang on it.
            seat.save(update_fields=("status", "version", "updated_at"))
            expired += 1
    return expired


def expire_verifications_job(context: Any, payload: dict) -> None:
    from community_base.jobs.runner import PermanentJobError

    del context
    if payload:
        raise PermanentJobError("invalid_event_verification_expiry_payload")
    expire_overdue()


def register_jobs() -> None:
    from community_base.jobs import registry

    registry.register_handler(HANDLER)(expire_verifications_job)
    registry.schedule(HANDLER, "*/15 * * * *", {}, name=SCHEDULE_NAME)
    # Replaced, not doubled: the package schedule has no backlog bound, so it
    # must never be the one an allowlist names.  Its handler stays registered.
    registry._schedules.pop(PACKAGE_SCHEDULE, None)
