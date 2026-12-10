"""Create missing invite codes on the durable scheduler (intake 8885c3d4).

A learner's first cohort-page view used to create their invite code -- an
INSERT inside a GET that sent the rest of the request to the primary.  Pages
now only read the code (``invite_links.stored_invite_code``); a new
registration's job creates it, and this job, fired by the dedicated worker
(``WORKER_LOCAL_SCHEDULES`` in ``website.settings.worker``), gives one to every
member with a confirmed registration who has none yet.  Registered at app
ready (``courses.apps``).
"""

from __future__ import annotations

import logging

from community_base.jobs import schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler

from courses.services.invite_links import create_missing_invite_codes

logger = logging.getLogger(__name__)

INVITE_CODES_HANDLER = "courses.invite-codes-backfill"
INVITE_CODES_SCHEDULE = "courses.invite-codes-backfill"


@register_handler(INVITE_CODES_HANDLER)
def dispatch_invite_codes_backfill(context: JobContext, payload: JobPayload) -> None:
    del context, payload
    missing = create_missing_invite_codes()
    logger.info("invite_codes_backfill missing=%d", missing)


schedule(
    INVITE_CODES_HANDLER,
    cron="*/10 * * * *",
    payload={},
    name=INVITE_CODES_SCHEDULE,
)
