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
from collections.abc import Iterable
from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from accounts.services.newsletter_relay import (
    CHECKED_CONSENT_HANDLER,
    CONSENT_HANDLER,
    OPT_OUT_HANDLER,
)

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
    CHECKED_CONSENT_HANDLER,
    OPT_OUT_HANDLER,
    "courses.registration_contacts",
    "event_registrants.newsletter_contacts",
    RECONCILE_HANDLER,
)

# -- Transactional mail / durable submit health (7 Dec 2026 Relay recovery) --
# When production transactional EmailDelivery rows go dead with a Relay
# transport/rejection code, or durable job submits fail in a burst, the ops
# mailbox must hear once -- not once per delivery -- plus one recovery when
# it clears.  This extends the sound newsletter ops-alert channel above
# (same purpose, same recipient guard, same counts-only summaries) instead
# of inventing a parallel alerter.
TRANSACTIONAL_ALERT_KIND = "transactional_mail_dead"
TRANSACTIONAL_RECOVERY_KIND = "transactional_mail_recovered"
TRANSACTIONAL_TEST_KIND = "transactional_mail_test"
# EmailDelivery.reason_code values that mean Relay refused or failed the send
# (kernel Relay raises relay_http_error for non-retryable HTTP; the deliver
# backend raises relay_mail_rejected as the durable job code and stores the
# Relay code on the delivery -- watch both so neither silence recurs).
TRANSACTIONAL_DEAD_REASONS = frozenset({"relay_http_error", "relay_mail_rejected"})
# JobIntent.last_error values that mean a durable submit or mail job failed.
# durable_submit_failed is written best-effort by core.relay_diagnostics when
# the scheduler submit itself raises; the relay_* codes are the Relay client
# failures that also surface as durable_job_submit_failed logs.
TRANSACTIONAL_SUBMIT_ERRORS = frozenset(
    {
        "relay_http_error",
        "relay_mail_rejected",
        "relay_unavailable",
        "relay_transport_error",
        "relay_timeout",
        "validation_error",
        "origin_not_configured",
        "durable_submit_failed",
    }
)
TRANSACTIONAL_LOOKBACK = timedelta(minutes=60)
# Handlers whose submit/execution failure means transactional mail or contact
# sync is down.  cb_mail.deliver covers every transactional send; the rest
# cover the contact pushes that died on 7 Dec 2026 with origin_not_configured.
TRANSACTIONAL_JOB_HANDLERS = (
    "cb_mail.deliver",
    "courses.registration_created",
    # The confirm click's follow-ups: the newsletter consent and the
    # contacts push behind it (intake 8fe34533).
    "courses.registration_confirmed",
    CONSENT_HANDLER,
    CHECKED_CONSENT_HANDLER,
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


def _precheck_db() -> str:
    """Use the local standby for read-only health checks outside a transaction."""

    from django.db import connections

    if "replica" in settings.DATABASES and not connections["default"].in_atomic_block:
        return "replica"
    return "default"


def stuck_push_jobs(now, *, using: str | None = None) -> int:
    from community_base.jobs.models import JobIntent

    Status = JobIntent.Status
    cutoff = now - STUCK_AFTER
    qs = JobIntent.objects
    if using is not None:
        qs = qs.using(using)
    return (
        qs.filter(handler__in=PUSH_HANDLERS, created_at__lt=cutoff)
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
    db = _precheck_db()
    problems = {"stuck_push_jobs": stuck_push_jobs(now, using=db)}
    latest = (
        NewsletterReconcileRun.objects.using(db)
        .filter(status=NewsletterReconcileRun.Status.FINISHED)
        .order_by("-started_at", "-id")
        .first()
    )
    if latest is None or latest.started_at < now - RECONCILE_MAX_AGE:
        problems["reconcile_missing"] = 1
    else:
        problems["unsynced_opted_in_older_than_24h"] = int(latest.counts.get("remaining_stale", 0))
    failed = (
        NewsletterReconcileRun.objects.using(db)
        .filter(
            status=NewsletterReconcileRun.Status.FAILED, started_at__gte=now - RECONCILE_MAX_AGE
        )
        .count()
    )
    problems["reconcile_failed_runs"] = failed
    return {key: value for key, value in problems.items() if value}


def send_ops_alert(kind: str, counts: dict[str, int], *, period: str) -> object:
    """Queue one ``ops-alert`` mail to the ops mailbox; replay-safe per period."""

    from community_base.mail.models import EmailDelivery
    from community_base.mail.service import MailConflict

    from course_management.package_mail import mail_idempotency_key, send_package_mail

    summary = "\n".join(f"- {key}: {int(value)}" for key, value in sorted(counts.items()))
    key = mail_idempotency_key(PURPOSE_OPS_ALERT, kind, period)
    try:
        return send_package_mail(
            purpose=PURPOSE_OPS_ALERT,
            to=ops_recipient(),
            context={"alert_kind": kind, "alert_summary": summary},
            idempotency_key=key,
            category="",
            user=None,
            sender=(getattr(settings, "OPS_ALERT_RELAY_SENDER_ID", "") or "").strip() or None,
        )
    except MailConflict:
        # This period's alert already went out with the counts of its first
        # firing; counts that changed since are reported next period.  Raising
        # here killed every health run (and the transactional check after it)
        # from 7 Dec 2026 on (intake a7543ac4).
        logger.info("ops_alert_already_sent", extra={"alert_kind": kind})
        return EmailDelivery.objects.filter(idempotency_key=key).first()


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


def transactional_problems(now=None, *, lookback: timedelta | None = None) -> dict[str, int]:
    """Nonzero counts when transactional mail or durable submit is down.

    Counts EmailDelivery rows that went dead with a Relay transport/rejection
    code, and durable jobs whose submit or execution failed with a Relay code,
    both inside the lookback window.  Ops-alert mails themselves are excluded
    so an alert about a broken Relay never re-triggers on its own undelivered
    alert.  Empty when healthy.
    """

    from community_base.jobs.models import JobIntent
    from community_base.mail.models import EmailDelivery

    now = now or timezone.now()
    window = lookback or TRANSACTIONAL_LOOKBACK
    cutoff = now - window
    db = _precheck_db()

    dead_deliveries = (
        EmailDelivery.objects.using(db)
        .filter(
            state=EmailDelivery.State.DEAD,
            reason_code__in=sorted(TRANSACTIONAL_DEAD_REASONS),
            updated_at__gte=cutoff,
        )
        .exclude(purpose=PURPOSE_OPS_ALERT)
        .count()
    )

    # Jobs linked to ops-alert deliveries are the alert channel itself, not
    # the transactional signal: exclude them so a dead Relay does not make
    # the alerter page itself in a loop.  Drop NULL job ids first: a single
    # NULL in a NOT IN subquery would suppress every row.
    ops_delivery_job_ids = (
        EmailDelivery.objects.using(db)
        .filter(purpose=PURPOSE_OPS_ALERT, job_id__isnull=False)
        .values_list("job_id", flat=True)
    )
    failed_jobs = (
        JobIntent.objects.using(db)
        .filter(
            handler__in=TRANSACTIONAL_JOB_HANDLERS,
            last_error__in=sorted(TRANSACTIONAL_SUBMIT_ERRORS),
            updated_at__gte=cutoff,
        )
        .exclude(pk__in=ops_delivery_job_ids)
        .count()
    )
    # A submit failure leaves the intent PENDING with no external id and a
    # persisted last_error (see core.relay_diagnostics): count those too, so
    # a durable_job_submit_failed spike pages even before any job runs.
    submit_stuck = (
        JobIntent.objects.filter(
            handler__in=TRANSACTIONAL_JOB_HANDLERS,
            status__in=[JobIntent.Status.PENDING, JobIntent.Status.SUBMITTED],
            last_error__in=sorted(TRANSACTIONAL_SUBMIT_ERRORS),
            updated_at__gte=cutoff,
        )
        .exclude(pk__in=ops_delivery_job_ids)
        .count()
    )
    # failed_jobs already includes PENDING/SUBMITTED rows above when they
    # carry a submit error; keep the keys distinct for the ops summary.
    problems = {
        "dead_deliveries": dead_deliveries,
        "failed_jobs": failed_jobs,
    }
    # submit_stuck overlaps failed_jobs by construction; report it only when
    # it adds information beyond the failed-jobs count.
    extra_stuck = max(0, submit_stuck - failed_jobs)
    if extra_stuck:
        problems["submit_stuck"] = extra_stuck
    return {key: value for key, value in problems.items() if value}


def transactional_alert_active(now=None) -> bool:
    """Whether a transactional burst alert is currently open (no recovery yet)."""

    from community_base.mail.models import EmailDelivery

    del now
    latest = (
        EmailDelivery.objects.filter(
            purpose=PURPOSE_OPS_ALERT,
        )
        .order_by("-created_at", "-id")
        .values_list("context_data", flat=True)[:20]
    )
    for context in latest:
        kind = context.get("alert_kind") if isinstance(context, dict) else None
        if kind == TRANSACTIONAL_ALERT_KIND:
            return True
        if kind == TRANSACTIONAL_RECOVERY_KIND:
            return False
    return False


def check_and_alert_transactional(now=None) -> dict[str, int]:
    """Hysteresis alert for transactional dead mail / submit failures.

    One alert for a burst, one recovery when it clears, no flood: while the
    signal stays bad after the first alert nothing new is queued; when it
    clears after an alert a single recovery is queued.
    """

    now = now or timezone.now()
    problems = transactional_problems(now)
    active = transactional_alert_active(now)
    if problems and not active:
        send_ops_alert(
            TRANSACTIONAL_ALERT_KIND,
            problems,
            period=now.strftime("transactional-%Y%m%d%H%M%S"),
        )
    elif not problems and active:
        send_ops_alert(
            TRANSACTIONAL_RECOVERY_KIND,
            {"recovered": 1},
            period=now.strftime("transactional-recovered-%Y%m%d%H%M%S"),
        )
    logger.info(
        "transactional_mail_health",
        extra={"problems": len(problems), "active": active, **problems},
    )
    return problems


def send_transactional_test_alert(now=None) -> object:
    """A clearly labelled ops-only drill firing for the transactional monitor."""

    now = now or timezone.now()
    return send_ops_alert(
        TRANSACTIONAL_TEST_KIND,
        {"drill": 1},
        period=now.strftime("transactional-test-%Y%m%d%H%M%S"),
    )


# -- Dead transactional delivery listing (Relay WAF edge-block follow-up) --
# Intake d44bb080: the Relay CloudFront per-IP rate limit answers bare HTTP
# 403 above 300 requests per 5 minutes; community-base marks that
# relay_http_error non-retryable, so the affected transactional deliveries go
# DEAD instead of retrying.  The WAF exemption lives in aws-infra (not this
# repo); the website-side follow-up lists the dead rows by id only -- never
# recipient addresses -- so the owner can approve a resend.  Listing never
# resends: a resend is a new audited delivery (community-base mail resend
# API) and happens only after explicit owner approval.
def list_dead_transactional_deliveries(
    *,
    since,
    until,
    reasons: Iterable[str] | None = None,
    limit: int = 1000,
) -> list[dict[str, str]]:
    """Dead transactional deliveries in ``[since, until)``, ids only, no PII.

    Only rows with a Relay transport/rejection ``reason_code`` (default
    ``TRANSACTIONAL_DEAD_REASONS``) count; the ops-alert channel itself is
    excluded like in :func:`transactional_problems`, so a dead alert never
    shows up as learner mail still owed.  Each entry carries the delivery
    id, purpose, reason code and timestamps -- never the recipient address.
    """

    from community_base.mail.models import EmailDelivery

    if since is None or until is None or since >= until:
        raise ValueError("since must be before until")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError("limit must be a positive integer")
    wanted = sorted(TRANSACTIONAL_DEAD_REASONS if reasons is None else reasons)
    if not wanted or any(not isinstance(reason, str) or not reason for reason in wanted):
        raise ValueError("reasons must be non-empty reason codes")
    rows = (
        EmailDelivery.objects.filter(
            state=EmailDelivery.State.DEAD,
            reason_code__in=wanted,
            updated_at__gte=since,
            updated_at__lt=until,
        )
        .exclude(purpose=PURPOSE_OPS_ALERT)
        .order_by("updated_at", "id")[:limit]
    )
    return [
        {
            "id": str(row.id),
            "purpose": row.purpose,
            "reason_code": row.reason_code,
            "created_at": row.created_at.isoformat(),
            "updated_at": row.updated_at.isoformat(),
        }
        for row in rows
    ]
