"""Fire an allowlisted set of registered schedules from the dedicated worker.

Production does not host the site's schedules on Relay
(``RELAY_SYNC_SCHEDULES=false``, and the ``dtc-website`` Relay client has no
webhook origin), so a registered ``schedule(...)`` never fires there.  The
worker fires only the schedules named in ``settings.WORKER_LOCAL_SCHEDULES``,
and only where Relay does not host schedules.  The owner activated the daily
operator registration digest (intake f47af4b3) and the host reminder planner.
The attendee reminder planner requires separate activation.

Each fire time becomes one durable job whose deduplication key names the
schedule and the minute, so restarts, overlapping polls and a second worker
never run the same fire twice.  A fire missed while the worker was down is
caught up within ``CATCH_UP``; anything older is left to the
``newsletter_sync_health`` "no reconciliation in 26 hours" alert.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from functools import partial

from community_base.jobs.dispatch import dispatch_after_commit
from community_base.jobs.registry import registered_schedules
from django.conf import settings
from django.db import InterfaceError, OperationalError, transaction
from django.utils import timezone

from core.worker_steps import record_step_failure

logger = logging.getLogger(__name__)

CATCH_UP = timedelta(minutes=60)
SCHEDULE_DISPATCH_STEP = "schedule-dispatch"
_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 6))


def _field_values(field: str, low: int, high: int) -> set[int]:
    values: set[int] = set()
    for part in field.split(","):
        base, _, step_text = part.partition("/")
        step = int(step_text) if step_text else 1
        if step < 1:
            raise ValueError("invalid cron step")
        if base == "*":
            start, end = low, high
        elif "-" in base:
            first, last = base.split("-", 1)
            start, end = int(first), int(last)
        else:
            start = int(base)
            end = high if step_text else start
        if not (low <= start <= end <= high):
            raise ValueError("cron value out of range")
        values.update(range(start, end + 1, step))
    return values


def cron_matches(cron: str, moment: datetime) -> bool:
    """True when the five-field UTC ``cron`` fires at ``moment``'s minute."""

    fields = cron.split()
    if len(fields) != 5:
        raise ValueError("cron schedule must contain five fields")
    minute, hour, day, month, weekday = (
        _field_values(field, low, high) for field, (low, high) in zip(fields, _RANGES, strict=True)
    )
    if 7 in weekday:
        weekday.add(0)
    cron_weekday = (moment.weekday() + 1) % 7  # cron: Sunday is 0
    day_ok = moment.day in day
    weekday_ok = cron_weekday in weekday
    # Standard cron: when both day fields are restricted, either may match.
    if fields[2] != "*" and fields[4] != "*":
        calendar_ok = day_ok or weekday_ok
    else:
        calendar_ok = day_ok and weekday_ok
    return moment.minute in minute and moment.hour in hour and moment.month in month and calendar_ok


def latest_fire(cron: str, now: datetime, window: timedelta = CATCH_UP) -> datetime | None:
    """The latest minute in ``(now - window, now]`` at which ``cron`` fires."""

    moment = now.astimezone(UTC).replace(second=0, microsecond=0)
    earliest = now - window
    while moment > earliest:
        if cron_matches(cron, moment):
            return moment
        moment -= timedelta(minutes=1)
    return None


def local_schedule_names() -> tuple[str, ...]:
    if getattr(settings, "RELAY_SYNC_SCHEDULES", True):
        return ()
    return tuple(getattr(settings, "WORKER_LOCAL_SCHEDULES", ()) or ())


def dispatch_due_schedules(
    now: datetime | None = None, *, committed_fires: dict[str, datetime] | None = None
) -> int:
    """Queue due fires, optionally remembering committed fires within one worker."""

    names = set(local_schedule_names())
    if not names:
        return 0
    now = now or timezone.now()
    queued = 0
    for definition in registered_schedules():
        if definition.name not in names:
            continue
        fire = latest_fire(definition.cron, now)
        if fire is None:
            continue
        if committed_fires is not None and committed_fires.get(definition.name) == fire:
            continue
        key = f"local-schedule:{definition.name}:{fire:%Y%m%dT%H%M}Z"
        try:
            with transaction.atomic():
                _intent, created = dispatch_after_commit(
                    definition.handler, key, definition.payload
                )
                if committed_fires is not None:
                    # The durable intent may still roll back with an enclosing transaction.
                    transaction.on_commit(
                        partial(committed_fires.__setitem__, definition.name, fire)
                    )
        except (OperationalError, InterfaceError):
            # The database itself: every schedule after this one fails the
            # same way, so the worker loop records it once.
            raise
        except Exception as error:
            # One schedule that cannot be queued (an unregistered handler, a
            # key conflict) must not stop the ones after it, and must not
            # pass unseen: the failure is stored for the dead-work notice.
            record_step_failure(SCHEDULE_DISPATCH_STEP, error, schedule=definition.name, now=now)
            continue
        if created:
            queued += 1
            logger.info(
                "worker_schedule_fired",
                extra={"schedule": definition.name, "fire": fire.isoformat()},
            )
    return queued
