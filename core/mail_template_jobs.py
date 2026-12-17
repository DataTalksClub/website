"""Refresh the mail template version pins on the durable scheduler.

Fired by the dedicated worker (``WORKER_LOCAL_SCHEDULES`` in
``website.settings.worker``). A template body edited and published with the
Relay CLI is pinned by new DTC deliveries within one run, without a website
or Relay release (``core.mail_template_versions``). Registered at app ready
(``core.apps``).
"""

from __future__ import annotations

import logging

from community_base.jobs import schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler

logger = logging.getLogger(__name__)

MAIL_TEMPLATE_VERSIONS_HANDLER = "core.mail-template-versions"
MAIL_TEMPLATE_VERSIONS_SCHEDULE = "core.mail-template-versions"


@register_handler(MAIL_TEMPLATE_VERSIONS_HANDLER)
def refresh_mail_template_versions(context: JobContext, payload: JobPayload) -> None:
    del context, payload
    from community_base.mail.relay import RelayMailError, configured_client

    from core.mail_template_versions import refresh_published_versions

    try:
        changes = refresh_published_versions(configured_client())
    except RelayMailError as error:
        # The next run retries; the pins stay as they are meanwhile.
        logger.warning("mail_template_versions_refresh_failed error=%s", error)
        return
    logger.info("mail_template_versions_refresh changed=%d", len(changes))


schedule(
    MAIL_TEMPLATE_VERSIONS_HANDLER,
    cron="*/5 * * * *",
    payload={},
    name=MAIL_TEMPLATE_VERSIONS_SCHEDULE,
)
