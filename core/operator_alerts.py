"""Send bounded operational failure notices without recipient or provider data.

Notices go to the ops mailbox (``settings.OPS_ALERT_EMAIL``) as durable
``ops-alert`` package mail, the same proven channel as the newsletter and
transactional health alerts.  The Telegram transport this replaced was never
configured in any deployed container, so every alert failed in the same
millisecond as the failure it reported (intake a7543ac4, 9 Dec 2026).

Deduplication: one mail per event per UTC hour, keyed by the mail idempotency
key, carrying the identifiers supplied by the caller. A notice that went dead
(for example the Relay edge refusing the worker's IP during the burst) or was
suppressed (transactional dry run) does not silence the rest of the hour:
the next occurrence queues a fresh notice, up to
``NOTICES_PER_EVENT_HOUR``, and the 15-minute health job re-queues a dead
latest notice once the burst is over (``resend_dead_notices``).
"""

import re
from collections.abc import Mapping
from datetime import timedelta
from uuid import UUID

from django.db import IntegrityError, transaction
from django.utils import timezone

GOOGLE_LINK_CONFLICT_ALERT = "google_account_link_conflicts"
EVENTS = frozenset(
    {
        "registration_contacts_failed",
        "newsletter_contacts_failed",
        "application_notification_failed",
        "application_notification_queue_failed",
        "homework_answer_key_unavailable",
        "content_sync_failed",
        GOOGLE_LINK_CONFLICT_ALERT,
    }
)
IDENTIFIERS = frozenset(
    {
        "registration_id",
        "event_registration_id",
        "signup_id",
        "delivery_id",
        "job_id",
        "notification_id",
        "user_id",
        "question_id",
        "homework_id",
        "sync_log_id",
        "audit_event_id",
    }
)
NOTICES_PER_EVENT_HOUR = 6
KEY_PREFIX = "operator-alert"
RESEND_WINDOW = timedelta(hours=2)
_SAFE_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


class OperatorAlertError(RuntimeError):
    """Only a fixed diagnostic code may escape the alert boundary."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def safe_error_fields(error: BaseException) -> dict[str, str | int]:
    """Log fields for a failure: the exception class and a fixed code only.

    ``reason`` is the error's own diagnostic code (Relay clients, this module)
    when it is a plain snake_case token, else ``unexpected``; ``status`` is the
    HTTP status a Relay client error carries.  Exception text never appears:
    it can hold recipient addresses, provider bodies or credential-bearing URLs.
    """

    code = getattr(error, "code", None)
    fields: dict[str, str | int] = {
        "error_type": type(error).__name__,
        "reason": code if isinstance(code, str) and _SAFE_CODE.fullmatch(code) else "unexpected",
    }
    status = getattr(error, "status", None)
    if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599:
        fields["status"] = status
    return fields


def _identifier(value):
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return str(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, str):
        try:
            parsed = UUID(value)
        except ValueError:
            pass
        else:
            if str(parsed) == value:
                return value
    raise OperatorAlertError("invalid_identifier")


def notify_operator_alert(event: str, identifiers: Mapping, *, now=None) -> None:
    """Queue one deduplicated ops-alert mail for ``event``; raise if impossible.

    Returns when a notice for this event and hour is queued or already
    queued/delivered.  Callers keep their failed state and handle this error
    independently. Never pass request bodies or exception text here.
    """
    if not isinstance(event, str) or event not in EVENTS or not isinstance(identifiers, Mapping):
        raise OperatorAlertError("invalid_event")
    if not identifiers or not identifiers.keys() <= IDENTIFIERS:
        raise OperatorAlertError("invalid_identifiers")
    lines = [f"- {key}: {_identifier(value)}" for key, value in sorted(identifiers.items())]
    if event == GOOGLE_LINK_CONFLICT_ALERT:
        heading = "Oldest Google link denial in the monitored hour"
        guidance = (
            f"Search the website worker logs for {event} and this audit_event_id "
            "to find the count and window_end. "
            "For all event IDs and reasons, filter the identity audit for denied "
            "accounts.identity.link_conflict events from Google in the hour ending at window_end."
        )
    else:
        heading = "First occurrence this hour:"
        guidance = (
            "Later occurrences in the same hour are not mailed again;"
            f" search the website worker logs for {event} for every id."
        )
    summary = "\n".join([heading, *lines, guidance])

    from community_base.mail.models import EmailDelivery

    from course_management.package_mail import mail_idempotency_key

    hour = (now or timezone.now()).strftime("%Y%m%d%H")
    for slot in range(1, NOTICES_PER_EVENT_HOUR + 1):
        period = hour if slot == 1 else f"{hour}-{slot}"
        key = mail_idempotency_key(KEY_PREFIX, event, period)
        state = (
            EmailDelivery.objects.filter(idempotency_key=key)
            .values_list("state", flat=True)
            .first()
        )
        if state in (EmailDelivery.State.DEAD, EmailDelivery.State.SUPPRESSED):
            # Never reached the mailbox: the next occurrence tries again.
            continue
        if state is not None:
            return
        queue_ops_alert(key, {"alert_kind": event, "alert_summary": summary})
        return
    raise OperatorAlertError("hourly_budget_exhausted")


def queue_ops_alert(key: str, context: dict, *, recipient: str | None = None) -> None:
    """Queue an ops notice with a caller-provided deduplication key."""
    from community_base.mail.models import EmailDelivery
    from community_base.mail.service import MailConflict
    from django.conf import settings

    from accounts.services.newsletter_sync_health import (
        PURPOSE_OPS_ALERT,
        OpsAlertRecipientError,
        ops_recipient,
    )
    from course_management.package_mail import send_package_mail

    try:
        address = recipient if recipient is not None else ops_recipient()
    except OpsAlertRecipientError:
        raise OperatorAlertError("invalid_recipient") from None
    sender = (getattr(settings, "OPS_ALERT_RELAY_SENDER_ID", "") or "").strip() or None
    try:
        # Own savepoint: a lost race on the key must not poison a caller's
        # outer transaction.
        with transaction.atomic():
            delivery = send_package_mail(
                purpose=PURPOSE_OPS_ALERT,
                to=address,
                context=context,
                idempotency_key=key,
                category="",
                user=None,
                sender=sender,
            )
    except (MailConflict, IntegrityError):
        # A concurrent failure queued this notice first.
        return
    except Exception:
        raise OperatorAlertError("queue_failed") from None
    if delivery.state == EmailDelivery.State.SUPPRESSED:
        raise OperatorAlertError("suppressed")


def resend_dead_notices(now=None) -> int:
    """Re-queue each event's latest notice if it went dead; return how many.

    The inline notice is queued the moment a failure happens, which is when the
    Relay edge may be refusing the worker's IP (9 Dec 2026 06:04Z: all four
    notices for one burst died with 403).  The 15-minute health job calls this
    after the burst, so the operator still hears.  Each resend gets its own
    key, so a resend that dies too is retried on the next run, for
    ``RESEND_WINDOW`` after the original notice.
    """

    from community_base.mail.models import EmailDelivery

    from accounts.services.newsletter_sync_health import PURPOSE_OPS_ALERT
    from course_management.package_mail import mail_idempotency_key

    now = now or timezone.now()
    latest: dict[str, EmailDelivery] = {}
    for delivery in EmailDelivery.objects.filter(
        purpose=PURPOSE_OPS_ALERT,
        idempotency_key__startswith=f"{KEY_PREFIX}:",
        created_at__gte=now - RESEND_WINDOW,
    ).order_by("created_at", "id"):
        kind = (delivery.context_data or {}).get("alert_kind")
        if kind in EVENTS:
            latest[kind] = delivery
    resent = 0
    for event, delivery in sorted(latest.items()):
        if delivery.state != EmailDelivery.State.DEAD:
            continue
        queue_ops_alert(
            mail_idempotency_key(KEY_PREFIX, event, f"resend-{delivery.pk}"),
            dict(delivery.context_data),
        )
        resent += 1
    return resent
