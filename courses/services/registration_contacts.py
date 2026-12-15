"""Push a saved registration's newsletter consent through the newsletter Relay client."""

import logging
from functools import partial
from uuid import UUID

from community_base.jobs import dispatch_after_commit
from community_base.jobs.models import JobIntent
from community_base.kernel.conf import get
from django.db import transaction

from accounts.services.newsletter_relay import (
    MAX_ATTEMPTS,
    consent_tags,
    opted_out_on_site_since,
    push_consent_unless_opted_out,
    tag_subscribed_contact,
)
from core.operator_alerts import notify_operator_alert, safe_error_fields
from course_management.mail_payloads import registration_email
from courses.models.cohort import HISTORICAL_CAMPAIGN_PREFIX, CourseRegistration

logger = logging.getLogger(__name__)
HANDLER = "courses.registration_contacts"
CONSENT_SOURCE = "course registration"


def report_contacts_failure(registration_id: int, error: BaseException | None = None) -> None:
    """Log the failure with its class and safe code, then alert ops (deduplicated).

    ``error`` is absent when the failure is an observed state (a submission
    left pending) rather than a raised exception.
    """
    reason = (
        safe_error_fields(error)
        if error is not None
        else {"error_type": "none", "reason": "submission_pending"}
    )
    logger.error(
        "registration_contacts_failed", extra={"registration_id": registration_id, **reason}
    )
    try:
        notify_operator_alert("registration_contacts_failed", {"registration_id": registration_id})
    except Exception as alert_error:
        logger.error(
            "registration_contacts_alert_failed",
            extra={"registration_id": registration_id, **safe_error_fields(alert_error)},
        )


def queue_registration_contacts(registration_id: int, *, stage: str = "") -> None:
    """A failed enqueue cannot invalidate an already saved registration.

    ``stage`` makes a later decision point its own job: the push queued at
    submit is skipped while the address is unconfirmed, so the confirmation
    click queues ``stage="confirmed"`` instead of replaying the first key.
    """
    key = f"registration-contacts:{registration_id}"
    if stage:
        key = f"{key}:{stage}"
    try:
        with transaction.atomic():
            intent, created = dispatch_after_commit(
                HANDLER,
                key,
                {"registration_id": registration_id},
                max_attempts=MAX_ATTEMPTS,
            )
            if created and get("JOBS_BACKEND") == "relay" and not get("RELAY_SUBMIT_ASYNC"):
                # In synchronous submit mode, the package swallows scheduler
                # submission errors and leaves a pending intent for its sweeper.
                # Observe that outcome after its callback so registration
                # failures alert too. In async mode, the intent stays PENDING
                # until the background thread finishes, and failures are logged
                # and stamped by core.relay_diagnostics.
                transaction.on_commit(partial(_check_submission, intent.pk, registration_id))
    except Exception as error:
        report_contacts_failure(registration_id, error)


def _check_submission(intent_id: UUID, registration_id: int) -> None:
    try:
        if not JobIntent.objects.filter(pk=intent_id, status=JobIntent.Status.PENDING).exists():
            return
    except Exception:
        pass
    report_contacts_failure(registration_id)


def registration_newsletter_consent(registration) -> bool:
    """A ticked box on a confirmed registration is consent only after double opt-in.

    Owner rule (Alexey, 2026-12-11): "for the newsletter I need double opt-in".
    A linked account must have confirmed its newsletter opt-in
    (``user.newsletter_subscribed`` is true, flipped only after clicking a real
    confirmation email from datatalks.club); an unconfirmed social signup
    whose ``newsletter-confirm`` email is still pending is never pushed to
    Relay.  An unlinked legacy registration (``user_id is None``) already
    required clicking our course confirmation email to set ``email_confirmed``.
    Only a later site opt-out by the same member outranks it.
    """

    if registration.campaign.slug.startswith(HISTORICAL_CAMPAIGN_PREFIX):
        return False
    if not registration.accepted_newsletter or not registration.email_confirmed:
        return False
    if registration.user_id is not None and not registration.user.newsletter_subscribed:
        return False
    consented_at = registration.email_confirmation_confirmed_at or registration.created_at
    return not opted_out_on_site_since(registration.user, consented_at)


def sync_registration_to_relay(registration_id: int) -> str:
    registration = (
        CourseRegistration.objects.select_related("campaign", "course__course", "user")
        .filter(pk=registration_id)
        .first()
    )
    if registration is None or registration.campaign.slug.startswith(HISTORICAL_CAMPAIGN_PREFIX):
        return "skipped"
    # A member already subscribed on the site was not asked again
    # (``has_newsletter_decision``), so a registration without a fresh tick
    # carries no new consent: their local flag may only add the course tags
    # to a contact Relay still holds subscribed.
    consented = registration_newsletter_consent(registration)
    member = registration.user is not None and registration.user.newsletter_subscribed
    if not consented and not member:
        return "skipped"
    tags = consent_tags(CONSENT_SOURCE) if consented else []
    if registration.course is not None:
        tags += [
            f"course-{registration.course.course.slug}",
            f"course-cohort-{registration.course.slug}",
        ]
    email = registration_email(registration)
    if consented:
        # A fresh, confirmed tick is consent; the push still never overrides
        # a global, audience or client unsubscribe, a bounce, a complaint or
        # a disabled newsletter category held in Relay.
        outcome = push_consent_unless_opted_out(email, tags)
    else:
        outcome = tag_subscribed_contact(email, tags)
    logger.info(
        "registration_contacts_synced",
        extra={"registration_id": registration_id, "outcome": outcome},
    )
    return outcome
