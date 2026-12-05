"""The daily operator digest of new course applications, on the durable scheduler.

Registered at app ready (``courses.apps``) and synced to Relay by
``manage.py sync_relay_schedules`` in the deploy's migration step, like the
other ``community_base.jobs`` schedules.
"""

from __future__ import annotations

from community_base.jobs import schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler

from courses.services.application_notifications import send_scheduled_application_digest

APPLICATION_DIGEST_HANDLER = "courses.application-digest"
APPLICATION_DIGEST_SCHEDULE = "courses.application-digest"


@register_handler(APPLICATION_DIGEST_HANDLER)
def dispatch_application_digest(context: JobContext, payload: JobPayload) -> None:
    del context, payload
    send_scheduled_application_digest()


# Cron runs in UTC. 07:00 UTC is 09:00 Europe/Berlin in summer, 08:00 UTC in
# winter; the handler sends only once 09:00 Berlin has passed and only if the
# day has no digest yet, so exactly one run sends. The later hourly runs are
# retries for a failed send and otherwise do nothing.
schedule(
    APPLICATION_DIGEST_HANDLER,
    cron="0 7,8,9,10,11 * * *",
    payload={},
    name=APPLICATION_DIGEST_SCHEDULE,
)
