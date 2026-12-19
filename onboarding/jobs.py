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
from dataclasses import dataclass
from typing import Any

from community_base.jobs import schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler

from core.mail_required import checked_context

logger = logging.getLogger(__name__)

DELIVER_HANDLER = "cb_mail.deliver"
#: ``community_base.jobs.dispatch_after_commit``'s default, which ``mail.send`` uses.
DELIVER_MAX_ATTEMPTS = 5
FOLLOWUP_HANDLER = "onboarding.send-followup"
FOLLOWUP_MAX_ATTEMPTS = 8
PURGE_HANDLER = "onboarding.purge-expired"
PURGE_SCHEDULE = "onboarding.purge-expired"


@dataclass(frozen=True)
class MailPolicy:
    template_version: int
    allowed: bool
    reason: str


def mail_policy(purpose: str, *, category: str, to: str, user: Any) -> MailPolicy:
    from community_base.kernel.conf import get
    from community_base.kernel.hooks import resolve
    from community_base.mail.service import _preference_decision, _template_version

    template_version = _template_version(purpose)
    resolver = get("MAIL_PREFERENCE_RESOLVER")
    resolver = resolve(resolver) if isinstance(resolver, str) else resolver
    allowed, reason = _preference_decision(
        resolver(purpose=purpose, category=category or None, to=to, user=user)
    )
    return MailPolicy(template_version, allowed, reason)


def queue_mail(
    *,
    purpose: str,
    to: str,
    context: dict[str, Any],
    idempotency_key: str,
    category: str,
    user: Any = None,
    extra: dict[str, Any] | None = None,
    policy: MailPolicy | None = None,
) -> Any:
    """Record one onboarding email in the caller's transaction; return its delivery.

    Skips the ``SELECT`` pre-check that ``community_base.mail.send`` runs before
    its ``INSERT`` by using ``INSERT ... ON CONFLICT DO NOTHING RETURNING``,
    only reading an existing delivery on conflict (and raising ``MailConflict``
    on mismatched immutable fields, matching ``mail.send``).  On PostgreSQL, a
    permitted delivery and its ``cb_mail.deliver`` job intent are written in a
    single data-modifying ``WITH`` statement (one primary round trip instead of
    three).  A suppressed delivery (an opt-out, the dry run) gets no job, as
    with ``mail.send``.
    """

    import uuid

    from community_base.jobs.dispatch import (
        DispatchConflict,
        _best_effort_submit,
        hash_key,
        hash_payload,
    )
    from community_base.jobs.models import JobIntent
    from community_base.jobs.registry import get_handler, validate_payload
    from community_base.kernel.context import current_context
    from community_base.mail.idempotency import IDEMPOTENCY_PATTERN
    from community_base.mail.models import EmailDelivery
    from community_base.mail.service import (
        MailConflict,
        MailError,
        _context_hash,
        _related_reference,
        _transport_options,
        _validate_identifier,
    )
    from django.db import DEFAULT_DB_ALIAS, connections, transaction
    from django.db.models.constants import OnConflict
    from django.db.models.sql import InsertQuery
    from django.utils import timezone

    from accounts.session_store import combined_cycle_write
    from courses.services.registration_flow import insert_job_intent_once

    using = DEFAULT_DB_ALIAS
    connection = connections[using]
    if not connection.in_atomic_block:
        raise MailError("durable mail requires an active transaction")
    _validate_identifier("purpose", purpose, 128)
    if not isinstance(to, str) or not to or len(to) > 254 or "@" not in to:
        raise MailError("invalid recipient")
    if not isinstance(context, dict):
        raise MailError("mail context must be an object")
    if not isinstance(idempotency_key, str) or not IDEMPOTENCY_PATTERN.fullmatch(idempotency_key):
        raise MailError("invalid mail idempotency key")

    category_value = category or ""
    transport_options = _transport_options(extra)
    context_hash = _context_hash(checked_context(purpose, context))
    related_type, related_id = _related_reference(None)
    immutable: dict[str, Any] = {
        "purpose": purpose,
        "category": category_value,
        "template_key": purpose,
        "recipient_email": to,
        "recipient_user_id": getattr(user, "pk", None),
        "context_hash": context_hash,
        "transport_options": transport_options,
        "sender_id": "",
        "related_object_type": related_type,
        "related_object_id": related_id,
    }
    policy = policy or mail_policy(purpose, category=category_value, to=to, user=user)
    allowed, reason = policy.allowed, policy.reason

    delivery_id = uuid.uuid4()
    delivery = EmailDelivery(
        id=delivery_id,
        idempotency_key=idempotency_key,
        state=EmailDelivery.State.PENDING if allowed else EmailDelivery.State.SUPPRESSED,
        reason_code="" if allowed else reason,
        context_data=dict(context),
        job=None,
        template_version=policy.template_version,
        **immutable,
    )
    delivery_query = InsertQuery(EmailDelivery, on_conflict=OnConflict.IGNORE)
    delivery_query.insert_values(EmailDelivery._meta.concrete_fields, [delivery])
    ((delivery_sql, delivery_params),) = delivery_query.get_compiler(using=using).as_sql()
    delivery_pk_col = connection.ops.quote_name(EmailDelivery._meta.pk.column)

    if allowed and combined_cycle_write(using):
        get_handler(DELIVER_HANDLER)
        job_payload = validate_payload({"delivery_id": str(delivery_id)})
        job_key = f"mail:{idempotency_key}"
        job_intent = JobIntent(
            handler=DELIVER_HANDLER,
            key_hash=hash_key(job_key),
            payload=job_payload,
            payload_hash=hash_payload(job_payload),
            max_attempts=DELIVER_MAX_ATTEMPTS,
            available_at=timezone.now(),
            correlation_id=current_context().correlation_id or "",
        )
        job_query = InsertQuery(JobIntent, on_conflict=OnConflict.IGNORE)
        job_query.insert_values(JobIntent._meta.concrete_fields, [job_intent])
        ((job_sql, job_params),) = job_query.get_compiler(using=using).as_sql()
        job_insert_head, job_values_tail = job_sql.split(" VALUES (", 1)
        job_placeholders, job_conflict_tail = job_values_tail.rsplit(") ON CONFLICT", 1)
        job_pk_col = connection.ops.quote_name(JobIntent._meta.pk.column)
        cte_sql = (
            f"WITH delivery AS ({delivery_sql} RETURNING {delivery_pk_col}), "
            f"job AS ({job_insert_head} SELECT {job_placeholders} FROM delivery "
            f"ON CONFLICT{job_conflict_tail} RETURNING {job_pk_col}) "
            f"SELECT (SELECT {delivery_pk_col} FROM delivery), "
            f"(SELECT {job_pk_col} FROM job)"
        )
        with connection.cursor() as cursor:
            cursor.execute(cte_sql, [*delivery_params, *job_params])
            created_delivery_id, created_job_id = cursor.fetchone()
        if created_delivery_id is not None:
            delivery._state.adding = False
            delivery._state.db = using
            if created_job_id is not None:
                intent_id = job_intent.id
                transaction.on_commit(
                    lambda: _best_effort_submit(intent_id), using=using, robust=True
                )
            else:
                existing_job = JobIntent.objects.using(using).get(key_hash=job_intent.key_hash)
                if (
                    existing_job.handler,
                    existing_job.payload_hash,
                    existing_job.max_attempts,
                ) != (job_intent.handler, job_intent.payload_hash, job_intent.max_attempts):
                    raise DispatchConflict(
                        "deduplication key conflicts with an existing durable job"
                    )
            return delivery
    else:
        with connection.cursor() as cursor:
            cursor.execute(f"{delivery_sql} RETURNING {delivery_pk_col}", delivery_params)
            created_delivery_id = cursor.fetchone()
        if created_delivery_id is not None:
            delivery._state.adding = False
            delivery._state.db = using
            if allowed:
                insert_job_intent_once(
                    DELIVER_HANDLER,
                    f"mail:{idempotency_key}",
                    {"delivery_id": str(delivery.id)},
                    max_attempts=DELIVER_MAX_ATTEMPTS,
                )
            return delivery

    existing = EmailDelivery.objects.using(using).get(idempotency_key=idempotency_key)
    if any(getattr(existing, field) != value for field, value in immutable.items()):
        raise MailConflict("idempotency key conflicts with an existing mail delivery")
    if existing.state == EmailDelivery.State.PENDING and existing.job_id is None:
        insert_job_intent_once(
            DELIVER_HANDLER,
            f"mail:{idempotency_key}",
            {"delivery_id": str(existing.id)},
            max_attempts=DELIVER_MAX_ATTEMPTS,
        )
    return existing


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
    from django.conf import settings
    from django.db import connections
    from django.utils import timezone

    from .models import PendingIntent
    from .services import PURGE_AFTER, purge_expired

    if "replica" in settings.DATABASES and not connections["default"].in_atomic_block:
        cutoff = timezone.now() - PURGE_AFTER
        if (
            not PendingIntent.objects.using("replica")
            .filter(completed_at__isnull=True, expires_at__lt=cutoff)
            .exists()
        ):
            logger.info("onboarding_intents_purged", extra={"deleted": 0})
            return
    deleted = purge_expired()
    logger.info("onboarding_intents_purged", extra={"deleted": deleted})


# Daily on the worker (``WORKER_LOCAL_SCHEDULES``), off the request path.
schedule(PURGE_HANDLER, cron="23 3 * * *", payload={}, name=PURGE_SCHEDULE)
