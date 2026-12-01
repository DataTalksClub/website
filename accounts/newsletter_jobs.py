"""Leased, retryable Relay pushes of a member's newsletter decisions."""

from community_base.jobs.registry import JobContext, JobPayload, register_handler
from community_base.jobs.runner import RetryableJobError

from accounts.services.newsletter_relay import (
    CONSENT_HANDLER,
    OPT_OUT_HANDLER,
    report_failure,
    sync_account_consent,
    sync_account_opt_out,
)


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
