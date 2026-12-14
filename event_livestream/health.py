"""Alert when the per-minute livestream reconcile stops ticking.

The reconcile schedule fires every minute from the dedicated worker.  On
2026-12-14 the worker produced no ``events.livestream_reconcile`` jobs from
10:45 through 11:01 CET, so the T-10 attendee notice for a prepared event
went out late.  The reconcile itself is clock-based and idempotent -- a late
tick still sends exactly one notice per prepared link -- so what was missing
was an observable signal that ticks had stalled.

This check runs on its own schedule (``events.livestream-stall-check``),
independent of the reconcile schedule definition, and pages the ops mailbox
through the shared ``ops-alert`` channel while due rows exist but no
reconcile job has succeeded recently.  Alerts are paced hourly, carry counts
only, and never touch attendee mail.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from django.utils import timezone

logger = logging.getLogger(__name__)

STALL_CHECK_HANDLER = "events.livestream_stall_check"
STALL_CHECK_SCHEDULE = "events.livestream-stall-check"
STALL_ALERT_KIND = "livestream_reconcile_stalled"
#: Missed per-minute ticks before the ops channel hears about it.
STALL_AFTER = timedelta(minutes=5)


def _needs_ticks(now: datetime) -> tuple[bool, int]:
    """Whether any livestream row wants a tick right now, and how many."""

    from event_livestream.services import due_rows

    pks = list(due_rows(now).values_list("pk", flat=True)[:200])
    return bool(pks), len(pks)


def _latest_reconcile_success_at(now: datetime) -> datetime | None:
    """The most recent successful reconcile completion, or ``None``."""

    from community_base.jobs.models import JobIntent

    from event_livestream.jobs import RECONCILE_HANDLER

    latest = (
        JobIntent.objects.filter(handler=RECONCILE_HANDLER, status=JobIntent.Status.SUCCEEDED)
        .order_by("-updated_at", "-id")
        .first()
    )
    return latest.updated_at if latest is not None else None


def _stuck_reconcile_jobs(now: datetime) -> int:
    """Reconcile jobs stuck in the dispatch or execution path."""

    from community_base.jobs.models import JobIntent

    from event_livestream.jobs import RECONCILE_HANDLER

    # A newer tick covers the same due rows as a failed older tick. The last
    # successful completion detects failed attempts that have not recovered.
    cutoff = now - STALL_AFTER
    return (
        JobIntent.objects.filter(handler=RECONCILE_HANDLER, created_at__lt=cutoff)
        .filter(
            status__in=[
                JobIntent.Status.PENDING,
                JobIntent.Status.SUBMITTED,
                JobIntent.Status.RUNNING,
            ]
        )
        .count()
    )


def stall_problems(now: datetime | None = None) -> dict[str, int]:
    """Nonzero counts when the reconcile has stalled; empty when healthy."""

    now = now or timezone.now()
    needed, due = _needs_ticks(now)
    if not needed:
        return {}
    success_at = _latest_reconcile_success_at(now)
    stuck = _stuck_reconcile_jobs(now)
    if success_at is not None and now - success_at < STALL_AFTER and not stuck:
        return {}
    stalled_minutes = 0 if success_at is None else int((now - success_at).total_seconds() // 60)
    problems = {"due_rows": due, "stalled_minutes": stalled_minutes}
    if stuck:
        problems["stuck_jobs"] = stuck
    return problems


def check_and_alert(now: datetime | None = None) -> dict[str, int]:
    """Page the ops channel when the reconcile has stalled; return the problems."""

    from accounts.services.newsletter_sync_health import send_ops_alert

    now = now or timezone.now()
    problems = stall_problems(now)
    if problems:
        send_ops_alert(
            STALL_ALERT_KIND,
            problems,
            period=now.strftime("livestream-stall-%Y%m%d%H"),
        )
    logger.info("livestream_stall_check", extra={"problems": len(problems), **problems})
    return problems
