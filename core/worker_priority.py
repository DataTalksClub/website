"""Run deadline-critical jobs before the bulk queue each worker tick.

Production runs ``JOBS_BACKEND=sync`` with ``RELAY_SYNC_SCHEDULES=false``:
``jobs_run_due`` claims due intents oldest-first and runs each handler
inline. A 5-minute reminder plan that fans out to hundreds of Relay mail
sends would otherwise hold the single worker loop while the per-minute
``events.livestream_reconcile`` (T-60 prepare, T-10 notice) waits behind it.
On 2026-12-14 that shape produced no reconcile creations 10:45-11:01 CET
for a valid prepared stream, then a post-restart heartbeat freeze
13:19:30-13:22 with one reconcile success at 13:21:16 once the bulk
cleared.

This helper reuses the durable claim path (one keyed intent, one
``lease_token`` conditional claim, retries keep the same key) and only
changes order: due livestream ticks are claimed and run first each tick,
so a blocking reminder batch cannot starve the livestream deadline. The
generic ``jobs_run_due`` that follows skips whatever is already
claimed/succeeded. No heartbeat is touched here: the single per-tick
touch in ``jobs_worker`` stays the honest liveness signal, while
``events.livestream-stall-check`` proves deadline progress.
"""

from __future__ import annotations

import logging

from django.utils import timezone

logger = logging.getLogger(__name__)

#: Deadline ticks that must not wait behind bulk reminder/mail work.
#: Stall check rides along so its own 5-minute signal never queues behind
#: the reconcile it watches.
PRIORITY_HANDLERS: tuple[str, ...] = (
    "events.livestream_reconcile",
    "events.livestream_stall_check",
)

PRIORITY_LIMIT = 10


def run_priority_due(*, limit: int = PRIORITY_LIMIT) -> tuple[int, int]:
    """Claim and run due priority intents first; return ``(found, submitted)``."""

    from community_base.jobs.backends import get_backend
    from community_base.jobs.models import JobIntent

    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1_000:
        raise ValueError("priority-job limit must be between 1 and 1000")
    intent_ids = list(
        JobIntent.objects.filter(
            handler__in=PRIORITY_HANDLERS,
            status__in=JobIntent.CLAIMABLE_STATUSES,
            available_at__lte=timezone.now(),
            lease_token__isnull=True,
        )
        .order_by("available_at", "created_at", "id")
        .values_list("id", flat=True)[:limit]
    )
    if not intent_ids:
        return 0, 0
    backend = get_backend()
    submitted = 0
    for intent_id in intent_ids:
        backend.submit(intent_id)
        submitted += 1
    logger.info("worker_priority_due", extra={"found": len(intent_ids)})
    return len(intent_ids), submitted
