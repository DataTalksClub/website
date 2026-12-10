"""Store missing homework statistics rows on the durable scheduler (intake 5dc7f3e2).

The stats page used to create a homework's ``HomeworkStatistics`` row on its
first view -- a primary write inside a ``GET``.  The page now shows the same
numbers computed in memory (``homework_statistics_preview``) and this job,
fired by the dedicated worker (``WORKER_LOCAL_SCHEDULES`` in
``website.settings.worker``), stores the rows: scored homeworks with no row,
or with one that miscounts their submissions.  Registered at app ready
(``courses.apps``).
"""

from __future__ import annotations

import logging

from community_base.jobs import schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler

from courses.assignment_statistics import backfill_homework_statistics

logger = logging.getLogger(__name__)

HOMEWORK_STATISTICS_HANDLER = "courses.homework-statistics-backfill"
HOMEWORK_STATISTICS_SCHEDULE = "courses.homework-statistics-backfill"


@register_handler(HOMEWORK_STATISTICS_HANDLER)
def dispatch_homework_statistics_backfill(context: JobContext, payload: JobPayload) -> None:
    del context, payload
    written = backfill_homework_statistics()
    logger.info("homework_statistics_backfill written=%d", written)


schedule(
    HOMEWORK_STATISTICS_HANDLER,
    cron="*/10 * * * *",
    payload={},
    name=HOMEWORK_STATISTICS_SCHEDULE,
)
