"""The daily operator digest of new course registrations, on the durable scheduler.

Registered at app ready (``courses.apps``). Production fires it from the
dedicated worker (``WORKER_LOCAL_SCHEDULES`` in ``website.settings.worker``,
``core.worker_schedules``); where Relay hosts schedules, ``manage.py
sync_relay_schedules`` syncs it in the deploy's migration step like the other
``community_base.jobs`` schedules.
"""

from __future__ import annotations

from community_base.jobs import schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler

from courses.services.registration_digest import send_scheduled_registration_digest

REGISTRATION_DIGEST_HANDLER = "courses.registration-digest"
REGISTRATION_DIGEST_SCHEDULE = "courses.registration-digest"


@register_handler(REGISTRATION_DIGEST_HANDLER)
def dispatch_registration_digest(context: JobContext, payload: JobPayload) -> None:
    del context, payload
    send_scheduled_registration_digest()


# Cron runs in UTC, hourly. 07:00 UTC is 09:00 Europe/Berlin in summer,
# 08:00 UTC in winter; the handler sends only once 09:00 Berlin has passed and
# only if the day has no digest yet, so exactly one run sends. Every later
# hour that day is a retry for a failed or missed send (a worker that was down
# at 09:00, a Relay outage) and otherwise does nothing.
schedule(
    REGISTRATION_DIGEST_HANDLER,
    cron="0 * * * *",
    payload={},
    name=REGISTRATION_DIGEST_SCHEDULE,
)
