"""Leased, retryable Relay pushes of a member's newsletter decisions."""

import logging

from community_base.jobs import schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler
from community_base.jobs.runner import RetryableJobError

from accounts.services.course_interest import CONTACTS_HANDLER
from accounts.services.newsletter_consent import (
    CONFIRM_MAIL_HANDLER,
    send_pending_signup_confirmation,
)
from accounts.services.newsletter_relay import (
    CHECKED_CONSENT_HANDLER,
    CONSENT_HANDLER,
    OPT_OUT_HANDLER,
    report_failure,
    sync_account_consent,
    sync_account_consent_checked,
    sync_account_opt_out,
)
from accounts.services.newsletter_sync_health import HEALTH_HANDLER, RECONCILE_HANDLER

logger = logging.getLogger(__name__)


def _user_id(payload: JobPayload) -> int:
    user_id = payload["user_id"]
    if not isinstance(user_id, int) or isinstance(user_id, bool):
        raise ValueError("invalid_user_id")
    return user_id


@register_handler(CONFIRM_MAIL_HANDLER)
def dispatch_newsletter_confirm_mail(context: JobContext, payload: JobPayload) -> None:
    """Send the pending ``newsletter-confirm`` email off the welcome POST thread."""

    del context
    user_id = _user_id(payload)
    send_pending_signup_confirmation(user_id)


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


@register_handler(CONTACTS_HANDLER)
def dispatch_course_interest_contacts(context: JobContext, payload: JobPayload) -> None:
    """Push one onboarding-confirmed download signup with its consent and interest tags."""

    del context
    from accounts.services.course_interest import sync_confirmed_interest

    signup_id = payload.get("signup_id")
    if not isinstance(signup_id, int) or isinstance(signup_id, bool):
        raise ValueError("invalid_signup_id")
    try:
        sync_confirmed_interest(signup_id)
    except Exception as error:
        report_failure({"signup_id": signup_id}, error)
        raise RetryableJobError("newsletter_contacts_failed") from None


@register_handler(CHECKED_CONSENT_HANDLER)
def dispatch_newsletter_consent_checked(context: JobContext, payload: JobPayload) -> None:
    del context
    user_id = _user_id(payload)
    try:
        sync_account_consent_checked(user_id)
    except Exception as error:
        report_failure({"user_id": user_id}, error)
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
    """Report gaps once, including when an old continuation is delivered."""

    del context, payload
    from accounts.services.newsletter_reconcile import reconcile

    reconcile()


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
