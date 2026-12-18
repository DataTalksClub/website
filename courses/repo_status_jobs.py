"""Hourly project-repository availability checks on the durable scheduler.

Registered at app ready (``courses.apps``) and fired in production by the
dedicated worker (``WORKER_LOCAL_SCHEDULES`` in ``website.settings.worker``).
Each run checks a small, time-boxed batch: first the failures waiting for
their confirming check (an hour after the first), then never-checked
repositories, then those last checked a week ago. So every repository is
re-checked weekly, a removal is confirmed within about two hours, and no run
outlives the job lease.
"""

from __future__ import annotations

from community_base.jobs import schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler

from courses.services.repo_availability import check_repositories

REPO_STATUS_HANDLER = "courses.project-repo-status"
REPO_STATUS_SCHEDULE = "courses.project-repo-status"
#: At ~1 request per second this stays well inside the 300 s job lease.
BATCH_LIMIT = 120
BATCH_SECONDS = 180.0


@register_handler(REPO_STATUS_HANDLER)
def dispatch_repo_status_check(context: JobContext, payload: JobPayload) -> None:
    del context, payload
    from core.worker_healthcheck import touch_worker_heartbeat

    # The batch may outlive the worker's 90 s heartbeat limit (BATCH_SECONDS
    # is 180): touch it per probe, or the host monitor pages a stale
    # jobs_worker every hour at :25 (2026-12-18 20:25Z and 21:25Z).
    check_repositories(
        limit=BATCH_LIMIT, max_seconds=BATCH_SECONDS, heartbeat=touch_worker_heartbeat
    )


schedule(REPO_STATUS_HANDLER, cron="23 * * * *", payload={}, name=REPO_STATUS_SCHEDULE)
