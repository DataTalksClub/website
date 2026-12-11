"""Push a confirmed event registration's newsletter consent to Relay ``dtc``.

Registering for an event with the box ticked is newsletter consent, but only
once the address is confirmed (``email-audience-merge.md`` rule 4): a signed-in
registration is confirmed at once (the account's own address), an email-form
registration when its emailed link is clicked.  A registration without consent
-- the box left unticked, or a signed-in subscriber who was not asked -- is
never pushed, and never as an unsubscribe (rule 6).  A push never overrides an
opt-out Relay holds (``push_consent_unless_opted_out``).
"""

from __future__ import annotations

from functools import partial
from uuid import UUID

from community_base.jobs.registry import JobContext, JobPayload, register_handler
from community_base.jobs.runner import RetryableJobError
from django.db import transaction

from accounts.services.newsletter_relay import (
    consent_tags,
    logger,
    opted_out_on_site_since,
    push_consent_unless_opted_out,
    queue_contacts_job,
    report_failure,
)

HANDLER = "event_registrants.newsletter_contacts"
CONSENT_SOURCE = "event registration"


def _confirmed_with_consent(registration) -> bool:
    from community_base.events.models import EventRegistration

    Status = EventRegistration.Status
    confirmed = (
        registration.status in {Status.CONFIRMED, Status.ATTENDED}
        and registration.verified_at is not None
        and registration.newsletter_consent is True
    )
    if not confirmed:
        return False
    # Double opt-in (Alexey, 2026-12-11): a linked account must have confirmed
    # its newsletter opt-in (``newsletter_subscribed`` is true) before anything
    # is pushed to Relay.  An unconfirmed social signup stays pending until it
    # clicks the ``newsletter-confirm`` link.
    if registration.user_id is not None and not registration.user.newsletter_subscribed:
        return False
    consented_at = registration.newsletter_consented_at or registration.verified_at
    return not opted_out_on_site_since(registration.user, consented_at)


def queue_event_newsletter_consent(registration) -> None:
    """After commit: push this registration's consent if it is confirmed."""

    if not _confirmed_with_consent(registration):
        return
    registration_id = str(registration.pk)
    transaction.on_commit(
        partial(
            queue_contacts_job,
            HANDLER,
            f"event-newsletter-contacts:{registration_id}:{registration.version}",
            {"registration_id": registration_id},
            {"event_registration_id": registration_id},
        )
    )


def sync_event_newsletter_consent(registration_id: str) -> str:
    from community_base.events.models import EventRegistration

    registration = (
        EventRegistration.objects.select_related("user").filter(pk=registration_id).first()
    )
    if registration is None or not _confirmed_with_consent(registration):
        return "skipped"
    outcome = push_consent_unless_opted_out(
        registration.normalized_email, consent_tags(CONSENT_SOURCE)
    )
    logger.info(
        "newsletter_consent_synced",
        extra={"event_registration_id": registration_id, "outcome": outcome},
    )
    return outcome


@register_handler(HANDLER)
def dispatch_event_newsletter_consent(context: JobContext, payload: JobPayload) -> None:
    del context
    registration_id = payload["registration_id"]
    try:
        registration_id = str(UUID(str(registration_id)))
    except ValueError:
        raise ValueError("invalid_registration_id") from None
    try:
        sync_event_newsletter_consent(registration_id)
    except Exception as error:
        report_failure({"event_registration_id": registration_id}, error)
        raise RetryableJobError("newsletter_contacts_failed") from None
