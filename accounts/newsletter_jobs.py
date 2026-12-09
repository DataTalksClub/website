"""Leased, retryable Relay pushes of a member's newsletter decisions."""

import logging
from datetime import timedelta

from community_base.jobs import dispatch_after_commit, schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler
from community_base.jobs.runner import RetryableJobError
from django.utils import timezone

from accounts.services.newsletter_relay import (
    CONSENT_HANDLER,
    OPT_OUT_HANDLER,
    report_failure,
    sync_account_consent,
    sync_account_opt_out,
)
from accounts.services.newsletter_sync_health import HEALTH_HANDLER, RECONCILE_HANDLER

logger = logging.getLogger(__name__)
MAX_PARTS = 80
CONTINUE_DELAY = timedelta(seconds=30)
HALT_DELAY = timedelta(minutes=15)


def _user_id(payload: JobPayload) -> int:
    user_id = payload["user_id"]
    if not isinstance(user_id, int) or isinstance(user_id, bool):
        raise ValueError("invalid_user_id")
    return user_id


@register_handler(CONSENT_HANDLER)
def dispatch_newsletter_consent(context: JobContext, payload: JobPayload) -> None:
    del context
    user_id = _user_id(payload)
    try:
        sync_account_consent(user_id)
    except Exception as error:
        report_failure({"user_id": user_id}, error)
        # No provider text, recipient data or configuration in job diagnostics.
        raise RetryableJobError("newsletter_contacts_failed") from None


@register_handler(OPT_OUT_HANDLER)
def dispatch_newsletter_opt_out(context: JobContext, payload: JobPayload) -> None:
    del context
    user_id = _user_id(payload)
    try:
        sync_account_opt_out(user_id)
    except Exception as error:
        report_failure({"user_id": user_id}, error)
        raise RetryableJobError("newsletter_contacts_failed") from None


@register_handler(RECONCILE_HANDLER)
def dispatch_newsletter_reconcile(context: JobContext, payload: JobPayload) -> None:
    """Daily: push every opted-in address missing from ``dtc-newsletter``."""

    del context
    from django.db import transaction

    from accounts.services.newsletter_reconcile import reconcile

    run = reconcile()
    part = int(payload.get("part", 0))
    # A bounded run leaves the rest for a continuation (pushed ones are on
    # the list by then); a report-only run never continues.
    # Each run is paced (~200 candidates), so a large backlog needs many parts;
    # after a Relay/edge refusal the continuation waits instead of retrying now.
    if run.applied and run.counts.get("deferred") and part < MAX_PARTS:
        delay = HALT_DELAY if run.counts.get("halted") else CONTINUE_DELAY
        with transaction.atomic():
            dispatch_after_commit(
                RECONCILE_HANDLER,
                f"newsletter-reconcile:{run.pk}:{part + 1}",
                {"part": part + 1},
                max_attempts=3,
                available_at=timezone.now() + delay,
            )


@register_handler(HEALTH_HANDLER)
def dispatch_newsletter_sync_health(context: JobContext, payload: JobPayload) -> None:
    """Every 15 minutes: alert the ops channel if the newsletter sync stopped."""

    del context, payload
    from accounts.services.newsletter_sync_health import (
        check_and_alert,
        check_and_alert_transactional,
    )
    from core.operator_alerts import resend_dead_notices, safe_error_fields

    try:
        resent = resend_dead_notices()
    except Exception as error:
        # Never let the resend stop the two health checks below.
        logger.error("operator_alert_resend_failed", extra=safe_error_fields(error))
    else:
        if resent:
            logger.info("operator_alert_resent", extra={"notices": resent})
    check_and_alert()
    check_and_alert_transactional()


# Cron runs in UTC.  The reconciliation runs once a day; the health check
# every 15 minutes (alerts are paced inside it).
schedule(RECONCILE_HANDLER, cron="30 4 * * *", payload={}, name="accounts.newsletter-reconcile")
schedule(HEALTH_HANDLER, cron="*/15 * * * *", payload={}, name="accounts.newsletter-sync-health")
