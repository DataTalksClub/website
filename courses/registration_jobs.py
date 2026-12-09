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
    CREATED_KINDS,
    REGISTRATION_CREATED_HANDLER,
    run_registration_created,
)
from courses.services.self_paced import ROLLOVER_HANDLER, run_rollover


@register_handler(HANDLER)
def dispatch_registration_contacts(context: JobContext, payload: JobPayload) -> None:
    del context
    registration_id = payload["registration_id"]
    if not isinstance(registration_id, int) or isinstance(registration_id, bool):
        raise ValueError("invalid_registration_id")
    try:
        sync_registration_to_relay(registration_id)
    except Exception as error:
        report_contacts_failure(registration_id, error)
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
    if kind not in CREATED_KINDS:
        raise ValueError("invalid_registration_created_kind")
    generation = payload.get("generation", "")
    if not isinstance(generation, str):
        raise ValueError("invalid_registration_created_generation")
    try:
        run_registration_created(registration_id, kind, generation)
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


@register_handler(ROLLOVER_HANDLER)
def dispatch_self_paced_rollover(context: JobContext, payload: JobPayload) -> None:
    del context
    campaign_id = payload["campaign_id"]
    cohort_id = payload["cohort_id"]
    for value in (campaign_id, cohort_id):
        if not isinstance(value, int) or isinstance(value, bool):
            raise ValueError("invalid_rollover_payload")
    try:
        run_rollover(campaign_id, cohort_id)
    except Exception:
        logger.error(
            "self_paced_rollover_failed", extra={"campaign_id": campaign_id, "cohort_id": cohort_id}
        )
        # No provider text, recipient data or configuration in job diagnostics.
        raise RetryableJobError("self_paced_rollover_failed") from None
