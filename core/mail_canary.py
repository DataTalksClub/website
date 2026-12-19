"""Hourly large-payload mail canary through the production Relay path.

From 16 to 18 December 2026 every Relay request above 8 KB from the new
production host got a 403 from the Relay edge: the host's addresses were not
in the trusted-caller IP sets.  Score mails, deadline reminders and
announcements died for two days while small mails passed, and the ops alerts
died on the same path, so nobody heard.

Once an hour the worker sends ONE real transactional message, purpose
``ops-mail-canary``, to the ops mailbox.  It is recorded as an ordinary
durable ``EmailDelivery`` and handed to the same package backend call the
``cb_mail.deliver`` job makes (same client, credentials, endpoint and host),
with a request body above 16 KB.  The handler makes that call itself, so it
sees Relay's answer: the HTTP status and the reason.  The half-hour run reads
the canary back from Relay and requires ``delivered``; it also sends again
when the hour's canary was not accepted, under the same idempotency key, so
a repaired path is seen within 30 minutes and Relay never sends two.

The canary never alerts through the path it watches.  It publishes its
verdict (``publish_canary_report``, the one place to switch the channel) for
``GET /health/mail-canary``; the ``mail-canary-watch`` GitHub workflow reads
that from outside the host and raises one alert when the canary starts
failing or goes stale and one when it recovers (``ci/mail_canary_watch.py``).

Off unless ``settings.MAIL_CANARY_ENABLED`` (on in production only).  The
recipient comes from deployment settings alone, never from a database row,
so the canary cannot mail a learner.  Runbook: ``_docs/runbooks/mail-canary.md``.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any

from community_base.jobs import schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.http import HttpRequest, JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET

logger = logging.getLogger(__name__)

PURPOSE = "ops-mail-canary"
MAIL_CANARY_HANDLER = "core.mail-canary"
MAIL_CANARY_SCHEDULE = "core.mail-canary"
#: Minute 5 sends the hour's canary; minute 35 reads it back from Relay.
MAIL_CANARY_CRON = "5,35 * * * *"
REPORT_CACHE_KEY = "ops-mail-canary:report:v1"
REPORT_TTL_SECONDS = 7 * 24 * 3600
#: The Relay edge refuses untrusted bodies above 8 KB; the canary stays well
#: above 16 KB so a raised limit cannot make it pass by accident.
PADDING_LINE = "{number:04d} canary padding keeps this request above the edge size limit"
PADDING_LINES = 320
#: Relay reports ``delivered`` within a minute; a canary still undelivered
#: after this long counts as lost.
SETTLE = timedelta(minutes=10)
DELIVERY_DEADLINE = timedelta(minutes=25)
READBACK_WINDOW = timedelta(hours=3)
#: Three missed half-hour runs: the job itself has stopped.
STALE_AFTER = timedelta(minutes=100)
ACCEPTED_STATES = frozenset({"queued", "provider_accepted", "delivered"})
#: Relay message statuses that mean the canary will never arrive.
LOST_STATUSES = frozenset(
    {"bounced", "hard_bounced", "complained", "failed", "dead", "suppressed", "skipped"}
)


@dataclass(frozen=True, slots=True)
class CanaryReport:
    """One run's verdict; only codes and counts, never an address."""

    status: str  # "ok" or "failing"
    checked_at: str
    canary: str
    stage: str = ""  # "config", "send" or "delivery" when failing
    reason: str = ""
    http_status: int | None = None
    delivery_state: str = ""
    relay_status: str = ""
    read_back_canary: str = ""


class CanaryConfigError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def canary_enabled() -> bool:
    return bool(getattr(settings, "MAIL_CANARY_ENABLED", False))


def canary_padding() -> str:
    return "\n".join(PADDING_LINE.format(number=number) for number in range(PADDING_LINES))


def canary_recipient() -> str:
    """The fixed internal mailbox, from deployment settings only."""

    from accounts.services.newsletter_sync_health import OpsAlertRecipientError, ops_recipient

    try:
        ops = ops_recipient()
    except OpsAlertRecipientError:
        raise CanaryConfigError("invalid_recipient") from None
    override = (getattr(settings, "MAIL_CANARY_RECIPIENT", "") or "").strip().lower()
    if not override:
        return ops
    people = {
        address.strip().lower()
        for address in getattr(settings, "APPLICATION_NOTIFICATION_OPERATORS", [])
    }
    if "@" not in override or override in people:
        raise CanaryConfigError("invalid_recipient")
    return override


def _error_fields(error: BaseException) -> tuple[str, int | None]:
    """The Relay client's own code and HTTP status for a failed send."""

    from core.operator_alerts import safe_error_fields

    cause = error.__cause__ if error.__cause__ is not None else error
    fields = safe_error_fields(cause)
    reason = str(fields["reason"])
    if reason == "unexpected":
        reason = f"unexpected_{type(cause).__name__}"[:64]
    relay_code = getattr(cause, "relay_error_code", None)
    if isinstance(relay_code, str) and relay_code.isascii() and relay_code:
        reason = f"{reason}:{relay_code[:64]}"
    status = fields.get("status")
    return reason, status if isinstance(status, int) else None


def _resolved_context(delivery: Any) -> dict[str, Any]:
    """What ``cb_mail.deliver`` hands the backend: the stored context, resolved."""

    from community_base.kernel.conf import get
    from community_base.kernel.hooks import resolve

    context = dict(delivery.context_data)
    resolver = get("MAIL_CONTEXT_RESOLVER")
    if resolver is None:
        return context
    resolver = resolve(resolver) if isinstance(resolver, str) else resolver
    resolved = resolver(delivery=delivery, context=context)
    if not isinstance(resolved, dict):
        raise CanaryConfigError("invalid_mail_context")
    return resolved


def _record(now: datetime) -> Any:
    """The hour's durable delivery, without a job: this handler submits it."""

    from community_base import mail

    from core.mail_required import checked_context

    canary_id = f"{now:%Y%m%d%H}"
    sender = (getattr(settings, "OPS_ALERT_RELAY_SENDER_ID", "") or "").strip() or None
    with transaction.atomic():
        return mail.send(
            purpose=PURPOSE,
            to=canary_recipient(),
            context=checked_context(
                PURPOSE, {"canary_id": canary_id, "canary_padding": canary_padding()}
            ),
            idempotency_key=f"{PURPOSE}:{canary_id}",
            sender=sender,
            enqueue=False,
        )


def send_canary(now: datetime) -> CanaryReport:
    """Send the hour's canary unless Relay already accepted it; report the answer."""

    from community_base.mail.backends import get_backend
    from community_base.mail.models import EmailDelivery

    canary_id = f"{now:%Y%m%d%H}"
    checked_at = now.isoformat()

    def failing(
        stage: str, reason: str, status: int | None = None, state: str = ""
    ) -> CanaryReport:
        return CanaryReport(
            status="failing",
            checked_at=checked_at,
            canary=canary_id,
            stage=stage,
            reason=reason,
            http_status=status,
            delivery_state=state,
        )

    try:
        delivery = _record(now)
    except CanaryConfigError as error:
        return failing("config", error.code)
    except Exception as error:
        return failing("config", f"record_failed_{type(error).__name__}"[:64])
    if delivery.state == EmailDelivery.State.SUPPRESSED:
        # The send policy (dry run) or Relay refuses this mailbox: no mail leaves.
        return failing("send", delivery.reason_code or "suppressed", state=delivery.state)
    if delivery.state not in ACCEPTED_STATES:
        try:
            get_backend().deliver(delivery, _resolved_context(delivery))
        except Exception as error:
            reason, status = _error_fields(error)
            state = (
                EmailDelivery.objects.filter(pk=delivery.pk).values_list("state", flat=True).first()
            )
            return failing("send", reason, status, str(state or ""))
        # Mirror of the deliver job: a backend that does not project the state itself.
        EmailDelivery.objects.filter(pk=delivery.pk, state=EmailDelivery.State.PENDING).update(
            state=EmailDelivery.State.PROVIDER_ACCEPTED
        )
        delivery.refresh_from_db()
    return CanaryReport(
        status="ok", checked_at=checked_at, canary=canary_id, delivery_state=delivery.state
    )


def read_back(now: datetime) -> tuple[str, str, str]:
    """``(canary id, Relay status, failure reason)`` of the newest settled canary.

    The reason is empty unless Relay says the canary is lost or it is still
    undelivered after ``DELIVERY_DEADLINE``.  A read that cannot answer (no
    Relay backend, a failed read, a page that does not hold the message) is
    not a failure: the send itself already proved or disproved the path.
    """

    from community_base.kernel.conf import get
    from community_base.mail.models import EmailDelivery
    from community_base.mail.relay import configured_client

    if get("MAIL_BACKEND") != "relay":
        return "", "", ""
    row = (
        EmailDelivery.objects.filter(
            purpose=PURPOSE,
            state__in=ACCEPTED_STATES,
            created_at__gte=now - READBACK_WINDOW,
            created_at__lte=now - SETTLE,
        )
        .order_by("-created_at")
        .first()
    )
    if row is None:
        return "", "", ""
    canary_id = str(row.idempotency_key).rsplit(":", 1)[-1]
    try:
        page = configured_client().messages_since(row.created_at - timedelta(minutes=1))
    except Exception as error:
        logger.warning("mail_canary_readback_failed", extra={"reason": _error_fields(error)[0]})
        return canary_id, "unreadable", ""
    status = next(
        (message.status for message in page if message.client_reference == row.idempotency_key),
        "",
    )
    if not status:
        return canary_id, "not_in_page", ""
    if status == "delivered":
        return canary_id, status, ""
    if status in LOST_STATUSES:
        return canary_id, status, f"relay_status_{status}"
    if now - row.created_at >= DELIVERY_DEADLINE:
        return canary_id, status, "not_delivered"
    return canary_id, status, ""


def check(now: datetime) -> CanaryReport:
    """Send (or resend) the hour's canary, then read the settled one back."""

    report = send_canary(now)
    canary_id, relay_status, lost_reason = read_back(now)
    fields = asdict(report) | {"relay_status": relay_status, "read_back_canary": canary_id}
    if report.status == "ok" and lost_reason:
        fields |= {"status": "failing", "stage": "delivery", "reason": lost_reason}
    return CanaryReport(**fields)


def publish_canary_report(report: CanaryReport) -> None:
    """Hand the verdict to the alert channel: the one place to switch it.

    The channel is outside this host on purpose.  The report is stored for
    ``GET /health/mail-canary``, which the ``mail-canary-watch`` workflow
    polls; the workflow owns the alert and its once-per-incident latch.
    """

    previous = cache.get(REPORT_CACHE_KEY)
    was = previous.get("status") if isinstance(previous, dict) else None
    extra = {key: value for key, value in asdict(report).items() if value not in ("", None)}
    if report.status == "failing":
        log = logger.error if was != "failing" else logger.warning
        log("mail_canary_failing", extra=extra)
    elif was == "failing":
        logger.warning("mail_canary_recovered", extra=extra)
    else:
        logger.info("mail_canary_ok", extra=extra)
    cache.set(REPORT_CACHE_KEY, asdict(report), REPORT_TTL_SECONDS)


@register_handler(MAIL_CANARY_HANDLER)
def run_mail_canary(context: JobContext, payload: JobPayload) -> str:
    """One canary run; a failing canary is reported, never raised as a dead job."""

    del context, payload
    if not canary_enabled():
        return "disabled"
    report = check(timezone.now())
    publish_canary_report(report)
    return report.status


def current_report(now: datetime) -> dict[str, Any]:
    """What the outside watcher reads: the last verdict, or why there is none."""

    if not canary_enabled():
        return {"status": "disabled"}
    report = cache.get(REPORT_CACHE_KEY)
    if isinstance(report, dict):
        try:
            checked_at = datetime.fromisoformat(str(report.get("checked_at")))
        except ValueError:
            checked_at = None
        if checked_at is not None and now - checked_at <= STALE_AFTER:
            return report
        return report | {"status": "stale", "stage": "job", "reason": "canary_job_not_running"}
    return _report_from_deliveries(now)


def _report_from_deliveries(now: datetime) -> dict[str, Any]:
    """The verdict the newest canary delivery row gives when no report is cached.

    The cache is shared between the worker and web only where Redis is
    configured, and a flushed cache must not blind the watcher: the durable
    rows still say whether Relay accepted the last canary, and the recorded
    Relay failure (``core.RelayRequestFailure``) says with which HTTP status.
    """

    from community_base.mail.models import EmailDelivery

    from core.models import RelayRequestFailure

    row = EmailDelivery.objects.filter(purpose=PURPOSE).order_by("-created_at").first()
    if row is None:
        return {"status": "unknown", "reason": "no_canary_yet"}
    report: dict[str, Any] = {
        "checked_at": row.created_at.isoformat(),
        "canary": str(row.idempotency_key).rsplit(":", 1)[-1],
        "delivery_state": row.state,
        "source": "deliveries",
    }
    if now - row.created_at > STALE_AFTER + timedelta(minutes=30):
        return report | {"status": "stale", "stage": "job", "reason": "canary_job_not_running"}
    if row.state in ACCEPTED_STATES:
        return report | {"status": "ok"}
    failure = (
        RelayRequestFailure.objects.filter(idempotency_key=row.idempotency_key)
        .order_by("-created_at", "-id")
        .first()
    )
    return report | {
        "status": "failing",
        "stage": "send",
        "reason": row.reason_code or row.state,
        "http_status": failure.status if failure is not None else None,
    }


@require_GET
def mail_canary_health(request: HttpRequest) -> JsonResponse:
    del request
    response = JsonResponse(current_report(timezone.now()))
    response["Cache-Control"] = "no-store"
    return response


schedule(
    MAIL_CANARY_HANDLER,
    cron=MAIL_CANARY_CRON,
    payload={},
    name=MAIL_CANARY_SCHEDULE,
)
