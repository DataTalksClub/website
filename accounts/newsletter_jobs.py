"""Leased, retryable Relay pushes of a member's newsletter decisions."""

from community_base.jobs import dispatch_after_commit, schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler
from community_base.jobs.runner import RetryableJobError

from accounts.services.newsletter_relay import (
    CONSENT_HANDLER,
    OPT_OUT_HANDLER,
    report_failure,
    sync_account_consent,
    sync_account_opt_out,
)
from accounts.services.newsletter_sync_health import HEALTH_HANDLER, RECONCILE_HANDLER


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
    except Exception:
        report_failure({"user_id": user_id})
        # No provider text, recipient data or configuration in job diagnostics.
        raise RetryableJobError("newsletter_contacts_failed") from None


@register_handler(OPT_OUT_HANDLER)
def dispatch_newsletter_opt_out(context: JobContext, payload: JobPayload) -> None:
    del context
    user_id = _user_id(payload)
    try:
        sync_account_opt_out(user_id)
    except Exception:
        report_failure({"user_id": user_id})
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
    if run.applied and run.counts.get("deferred") and part < 20:
        with transaction.atomic():
            dispatch_after_commit(
                RECONCILE_HANDLER,
                f"newsletter-reconcile:{run.pk}:{part + 1}",
                {"part": part + 1},
                max_attempts=3,
            )


@register_handler(HEALTH_HANDLER)
def dispatch_newsletter_sync_health(context: JobContext, payload: JobPayload) -> None:
    """Every 15 minutes: alert the ops channel if the newsletter sync stopped."""

    del context, payload
    from accounts.services.newsletter_sync_health import (
        check_and_alert,
        check_and_alert_transactional,
    )

    check_and_alert()
    check_and_alert_transactional()


# Cron runs in UTC.  The reconciliation runs once a day; the health check
# every 15 minutes (alerts are paced inside it).
schedule(RECONCILE_HANDLER, cron="30 4 * * *", payload={}, name="accounts.newsletter-reconcile")
schedule(HEALTH_HANDLER, cron="*/15 * * * *", payload={}, name="accounts.newsletter-sync-health")
