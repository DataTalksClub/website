"""Alert the ops channel when the newsletter sync to Relay stops.

The sync has stopped when

* a newsletter push job (account consent/opt-out, course or event
  registration consent, reconciliation) has been failed or pending for more
  than 30 minutes, or
* the latest reconciliation found opted-in addresses older than 24 hours that
  are still not on the Weekly list (``dtc``/``dtc-newsletter``), or
* no reconciliation finished in the last 26 hours.

Alerts go only to ``settings.OPS_ALERT_EMAIL`` -- the shared ops bot mailbox
-- through the ``ops-alert`` mail purpose, never to the owner or another
person, and carry counts only.  Repeats are paced by the mail idempotency key:
stuck jobs at most hourly, gap and staleness alerts at most daily.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from accounts.services.newsletter_relay import CONSENT_HANDLER, OPT_OUT_HANDLER

logger = logging.getLogger(__name__)

PURPOSE_OPS_ALERT = "ops-alert"
ALERT_KIND = "newsletter_sync_stopped"
TEST_KIND = "newsletter_sync_test"
STUCK_AFTER = timedelta(minutes=30)
RECONCILE_MAX_AGE = timedelta(hours=26)
DEAD_LOOKBACK = timedelta(days=7)
RECONCILE_HANDLER = "accounts.newsletter_reconcile"
HEALTH_HANDLER = "accounts.newsletter_sync_health"
PUSH_HANDLERS = (
    CONSENT_HANDLER,
    OPT_OUT_HANDLER,
    "courses.registration_contacts",
    "event_registrants.newsletter_contacts",
    RECONCILE_HANDLER,
)


class OpsAlertRecipientError(RuntimeError):
    pass


def ops_recipient() -> str:
    """The ops mailbox; refuses an empty value or a person's operator address."""

    recipient = (getattr(settings, "OPS_ALERT_EMAIL", "") or "").strip().lower()
    people = {
        address.strip().lower()
        for address in getattr(settings, "APPLICATION_NOTIFICATION_OPERATORS", [])
    }
    if not recipient or "@" not in recipient or recipient in people:
        raise OpsAlertRecipientError("ops_alert_recipient_invalid")
    return recipient


def stuck_push_jobs(now) -> int:
    from community_base.jobs.models import JobIntent

    Status = JobIntent.Status
    cutoff = now - STUCK_AFTER
    return (
        JobIntent.objects.filter(handler__in=PUSH_HANDLERS, created_at__lt=cutoff)
        .filter(
            Q(status__in=[Status.PENDING, Status.SUBMITTED, Status.RUNNING, Status.FAILED])
            | Q(status=Status.DEAD, updated_at__gte=now - DEAD_LOOKBACK)
        )
        .count()
    )


def sync_problems(now=None) -> dict[str, int]:
    """Nonzero counts for every way the sync has stopped; empty when healthy."""

    from accounts.models import NewsletterReconcileRun

    now = now or timezone.now()
    problems = {"stuck_push_jobs": stuck_push_jobs(now)}
    latest = (
        NewsletterReconcileRun.objects.filter(status=NewsletterReconcileRun.Status.FINISHED)
        .order_by("-started_at", "-id")
        .first()
    )
    if latest is None or latest.started_at < now - RECONCILE_MAX_AGE:
        problems["reconcile_missing"] = 1
    else:
        problems["unsynced_opted_in_older_than_24h"] = int(latest.counts.get("remaining_stale", 0))
    failed = NewsletterReconcileRun.objects.filter(
        status=NewsletterReconcileRun.Status.FAILED, started_at__gte=now - RECONCILE_MAX_AGE
    ).count()
    problems["reconcile_failed_runs"] = failed
    return {key: value for key, value in problems.items() if value}


def send_ops_alert(kind: str, counts: dict[str, int], *, period: str) -> object:
    """Queue one ``ops-alert`` mail to the ops mailbox; replay-safe per period."""

    from course_management.package_mail import mail_idempotency_key, send_package_mail

    summary = "\n".join(f"- {key}: {int(value)}" for key, value in sorted(counts.items()))
    return send_package_mail(
        purpose=PURPOSE_OPS_ALERT,
        to=ops_recipient(),
        context={"alert_kind": kind, "alert_summary": summary},
        idempotency_key=mail_idempotency_key(PURPOSE_OPS_ALERT, kind, period),
        category="",
        user=None,
    )


def check_and_alert(now=None) -> dict[str, int]:
    """Alert the ops channel about every current problem; return the problems."""

    now = now or timezone.now()
    problems = sync_problems(now)
    hourly = {k: v for k, v in problems.items() if k == "stuck_push_jobs"}
    daily = {k: v for k, v in problems.items() if k != "stuck_push_jobs"}
    if hourly:
        send_ops_alert(ALERT_KIND, hourly, period=now.strftime("jobs-%Y%m%d%H"))
    if daily:
        send_ops_alert(ALERT_KIND, daily, period=now.strftime("gaps-%Y%m%d"))
    logger.info("newsletter_sync_health", extra={"problems": len(problems), **problems})
    return problems


def send_test_alert(now=None) -> object:
    """A clearly marked test firing; goes to the ops mailbox like a real alert."""

    now = now or timezone.now()
    return send_ops_alert(TEST_KIND, {"test": 1}, period=now.strftime("test-%Y%m%d%H%M%S"))
