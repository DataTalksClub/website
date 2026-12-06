"""Push a saved registration's newsletter consent through the newsletter Relay client."""

import logging
from functools import partial
from uuid import UUID

from community_base.jobs import dispatch_after_commit
from community_base.jobs.models import JobIntent
from community_base.kernel.conf import get
from django.db import transaction

from accounts.services.newsletter_relay import MAX_ATTEMPTS, push_consent
from core.operator_alerts import notify_operator_alert
from course_management.mail_payloads import registration_email
from courses.models.cohort import CourseRegistration

logger = logging.getLogger(__name__)
HANDLER = "courses.registration_contacts"


def report_contacts_failure(registration_id: int) -> None:
    logger.error("registration_contacts_failed", extra={"registration_id": registration_id})
    try:
        notify_operator_alert("registration_contacts_failed", {"registration_id": registration_id})
    except Exception:
        logger.error(
            "registration_contacts_alert_failed", extra={"registration_id": registration_id}
        )


def queue_registration_contacts(registration_id: int) -> None:
    """A failed enqueue cannot invalidate an already saved registration."""
    try:
        with transaction.atomic():
            intent, created = dispatch_after_commit(
                HANDLER,
                f"registration-contacts:{registration_id}",
                {"registration_id": registration_id},
                max_attempts=MAX_ATTEMPTS,
            )
            if created and get("JOBS_BACKEND") == "relay":
                # The package deliberately swallows scheduler submission errors
                # and leaves a pending intent for its sweeper. Observe that
                # outcome after its callback so registration failures alert too.
                transaction.on_commit(partial(_check_submission, intent.pk, registration_id))
    except Exception:
        report_contacts_failure(registration_id)


def _check_submission(intent_id: UUID, registration_id: int) -> None:
    try:
        if not JobIntent.objects.filter(pk=intent_id, status=JobIntent.Status.PENDING).exists():
            return
    except Exception:
        pass
    report_contacts_failure(registration_id)


def sync_registration_to_relay(registration_id: int) -> None:
    registration = CourseRegistration.objects.select_related("course__course", "user").get(
        pk=registration_id
    )
    # Imports never enqueue this job; replay must not invent newsletter consent.
    # A registration with an account follows the account's newsletter state:
    # a member who was already subscribed is not asked again
    # (``has_newsletter_decision``) and still gets the course tags, while a box
    # ticked at registration is only an opt-in until the account's own
    # confirmation click (owner rule 2026-12-06) -- that click pushes it.
    # Nobody who said no is ever resubscribed.
    if registration.user is not None:
        if not registration.user.newsletter_subscribed:
            return
    elif not registration.accepted_newsletter:
        return
    tags = []
    if registration.course is not None:
        tags = [
            f"course-{registration.course.course.slug}",
            f"course-cohort-{registration.course.slug}",
        ]
    push_consent(registration_email(registration), tags)
    logger.info("registration_contacts_synced", extra={"registration_id": registration_id})
