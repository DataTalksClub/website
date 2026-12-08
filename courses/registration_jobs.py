"""Leased, retryable registration side effects after the row commits."""

import logging

from community_base.jobs.registry import JobContext, JobPayload, register_handler
from community_base.jobs.runner import RetryableJobError

from courses.registration_confirmation import (
    CONFIRMATION_SEND_HANDLER,
    CONFIRMED_FOLLOWUPS_HANDLER,
    run_confirmation_send,
    run_confirmed_followups,
)
from courses.services.registration_contacts import (
    HANDLER,
    report_contacts_failure,
    sync_registration_to_relay,
)
from courses.services.registration_flow import (
    CONFIRMATION_KIND,
    REGISTERED_KIND,
    REGISTRATION_CREATED_HANDLER,
    run_registration_created,
)


@register_handler(HANDLER)
def dispatch_registration_contacts(context: JobContext, payload: JobPayload) -> None:
    del context
    registration_id = payload["registration_id"]
    if not isinstance(registration_id, int) or isinstance(registration_id, bool):
        raise ValueError("invalid_registration_id")
    try:
        sync_registration_to_relay(registration_id)
    except Exception:
        report_contacts_failure(registration_id)
        # No provider text, recipient data or configuration in job diagnostics.
        raise RetryableJobError("registration_contacts_failed") from None


logger = logging.getLogger(__name__)


@register_handler(REGISTRATION_CREATED_HANDLER)
def dispatch_registration_created(context: JobContext, payload: JobPayload) -> None:
    del context
    registration_id = payload["registration_id"]
    kind = payload["kind"]
    if not isinstance(registration_id, int) or isinstance(registration_id, bool):
        raise ValueError("invalid_registration_id")
    if kind not in (CONFIRMATION_KIND, REGISTERED_KIND):
        raise ValueError("invalid_registration_created_kind")
    try:
        run_registration_created(registration_id, kind)
    except Exception:
        logger.error("registration_created_failed", extra={"registration_id": registration_id})
        # No provider text, recipient data or configuration in job diagnostics.
        raise RetryableJobError("registration_created_failed") from None


@register_handler(CONFIRMATION_SEND_HANDLER)
def dispatch_confirmation_send(context: JobContext, payload: JobPayload) -> None:
    del context
    registration_id = payload["registration_id"]
    generation = payload["generation"]
    if not isinstance(registration_id, int) or isinstance(registration_id, bool):
        raise ValueError("invalid_registration_id")
    if not isinstance(generation, str) or len(generation) != 24:
        raise ValueError("invalid_confirmation_generation")
    try:
        run_confirmation_send(registration_id, generation)
    except Exception:
        logger.error(
            "registration_confirmation_send_failed", extra={"registration_id": registration_id}
        )
        # No provider text, recipient data or configuration in job diagnostics.
        raise RetryableJobError("registration_confirmation_send_failed") from None


@register_handler(CONFIRMED_FOLLOWUPS_HANDLER)
def dispatch_confirmed_followups(context: JobContext, payload: JobPayload) -> None:
    del context
    registration_id = payload["registration_id"]
    if not isinstance(registration_id, int) or isinstance(registration_id, bool):
        raise ValueError("invalid_registration_id")
    try:
        run_confirmed_followups(registration_id)
    except Exception:
        logger.error("registration_confirmed_failed", extra={"registration_id": registration_id})
        # No provider text, recipient data or configuration in job diagnostics.
        raise RetryableJobError("registration_confirmed_failed") from None
