"""Per-minute livestream reconcile, fired by the dedicated worker.

The schedule runs only where it is named in ``WORKER_LOCAL_SCHEDULES``
(``website.settings.worker``); each fire is one durable job keyed by its
minute, so a restart or a second worker never runs the same minute twice.
"""

from __future__ import annotations

from community_base.jobs import schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler

from .services import reconcile_due

RECONCILE_HANDLER = "events.livestream_reconcile"
RECONCILE_SCHEDULE = "events.livestream-reconcile"


@register_handler(RECONCILE_HANDLER)
def run_reconcile(context: JobContext, payload: JobPayload) -> None:
    del context, payload
    reconcile_due()


schedule(RECONCILE_HANDLER, cron="* * * * *", payload={}, name=RECONCILE_SCHEDULE)
