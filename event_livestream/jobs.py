"""Per-minute livestream reconcile, fired by the dedicated worker.

The schedule runs only where it is named in ``WORKER_LOCAL_SCHEDULES``
(``website.settings.worker``); each fire is one durable job keyed by its
minute, so a restart or a second worker never runs the same minute twice.
"""

from __future__ import annotations

from community_base.jobs import schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler

from .health import STALL_CHECK_HANDLER, STALL_CHECK_SCHEDULE
from .services import reconcile_due

RECONCILE_HANDLER = "events.livestream_reconcile"
RECONCILE_SCHEDULE = "events.livestream-reconcile"


@register_handler(RECONCILE_HANDLER)
def run_reconcile(context: JobContext, payload: JobPayload) -> None:
    del context, payload
    reconcile_due()


@register_handler(STALL_CHECK_HANDLER)
def run_stall_check(context: JobContext, payload: JobPayload) -> None:
    """Every 5 minutes: alert the ops channel if the reconcile stopped ticking."""

    del context, payload
    from .health import check_and_alert

    check_and_alert()


schedule(RECONCILE_HANDLER, cron="* * * * *", payload={}, name=RECONCILE_SCHEDULE)
schedule(
    STALL_CHECK_HANDLER,
    cron="*/5 * * * *",
    payload={},
    name=STALL_CHECK_SCHEDULE,
)
