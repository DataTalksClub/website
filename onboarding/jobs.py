"""The onboarding engine's mail write and its worker schedule (intake 3ce11420).

* ``queue_mail`` records an onboarding email (the confirmation link, the
  follow-up) as the package's durable delivery row, and writes its
  ``cb_mail.deliver`` job with one ``INSERT ... ON CONFLICT DO NOTHING``
  instead of the package's savepoint, read, savepoint, INSERT and two
  releases.  Same delivery row, same idempotency key, same job key
  (``mail:<key>``) and payload as ``community_base.mail.send`` writes, so a
  repeated send replays the first delivery and never queues a second job.
  A job payload may not carry an address or a link (the package refuses
  them), which is why the delivery row is still written in the request.
* ``onboarding.send-followup``: the follow-up email of a completed intent is
  one job row (``{"intent_id": ...}``) written with the intent; the worker
  builds the email from the intent and records it under the same
  idempotency key as before.  A Slack completion therefore holds the Slack
  graph lock across one INSERT, not across the mail statements.
* ``onboarding.purge-expired``: the daily purge of unconfirmed intents whose
  link expired ``PURGE_AFTER`` ago, which every submit used to run.
"""

from __future__ import annotations

import logging
from typing import Any

from community_base.jobs import schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler

logger = logging.getLogger(__name__)

DELIVER_HANDLER = "cb_mail.deliver"
#: ``community_base.jobs.dispatch_after_commit``'s default, which ``mail.send`` uses.
DELIVER_MAX_ATTEMPTS = 5
FOLLOWUP_HANDLER = "onboarding.send-followup"
FOLLOWUP_MAX_ATTEMPTS = 8
PURGE_HANDLER = "onboarding.purge-expired"
PURGE_SCHEDULE = "onboarding.purge-expired"


def queue_mail(
    *,
    purpose: str,
    to: str,
    context: dict[str, Any],
    idempotency_key: str,
    category: str,
    user: Any = None,
    extra: dict[str, Any] | None = None,
) -> Any:
    """Record one onboarding email in the caller's transaction; return its delivery.

    ``mail.send(enqueue=False)`` writes the delivery row (or returns the one
    already recorded under ``idempotency_key``); the deliver job follows as
    one statement.  A suppressed delivery (an opt-out, the dry run) gets no
    job, as with ``mail.send``.
    """

    from community_base.mail import send as package_send
    from community_base.mail.models import EmailDelivery

    from courses.services.registration_flow import insert_job_intent_once

    delivery = package_send(
        purpose=purpose,
        to=to,
        context=context,
        idempotency_key=idempotency_key,
        category=category,
        user=user,
        extra=extra,
        enqueue=False,
    )
    if delivery.state == EmailDelivery.State.PENDING and delivery.job_id is None:
        insert_job_intent_once(
            DELIVER_HANDLER,
            f"mail:{idempotency_key}",
            {"delivery_id": str(delivery.id)},
            max_attempts=DELIVER_MAX_ATTEMPTS,
        )
    return delivery


def queue_followup(intent_id: int) -> bool:
    """The completed intent's follow-up email as one job row; one statement."""

    from courses.services.registration_flow import insert_job_intent_once

    return insert_job_intent_once(
        FOLLOWUP_HANDLER,
        f"onboarding-followup:{intent_id}",
        {"intent_id": intent_id},
        max_attempts=FOLLOWUP_MAX_ATTEMPTS,
    )


@register_handler(FOLLOWUP_HANDLER)
def run_send_followup(context: JobContext, payload: JobPayload) -> None:
    del context
    intent_id = payload.get("intent_id")
    if not isinstance(intent_id, int) or isinstance(intent_id, bool):
        raise ValueError("invalid_onboarding_followup_payload")
    from .services import send_followup_mail

    send_followup_mail(intent_id)


@register_handler(PURGE_HANDLER)
def run_purge_expired(context: JobContext, payload: JobPayload) -> None:
    del context, payload
    from .services import purge_expired

    deleted = purge_expired()
    logger.info("onboarding_intents_purged", extra={"deleted": deleted})


# Daily on the worker (``WORKER_LOCAL_SCHEDULES``), off the request path.
schedule(PURGE_HANDLER, cron="23 3 * * *", payload={}, name=PURGE_SCHEDULE)
