"""Applicant decisions and operator recipients for application-style registration.

Applicant side (mirror of CMP intake 4d0452a8, ``application-approved`` /
``application-rejected``): an operator approve/reject decision emails the
applicant once per decision. Repeated decisions do not enqueue again; a
changed decision is a different purpose/key and sends anew.

Operator side: a new application emails the operators nothing. The daily
``courses.registration-digest`` (``courses.services.registration_digest``,
mirror of CMP's ``registration-digest-operator``) counts every new
registration and links each application campaign's review queue. Operators
are ``alexey@datatalks.club`` plus ``APPLICATION_NOTIFICATION_OPERATORS``
(normalized, deduplicated, default always retained). Transport is the durable
package mail path (``community_base.mail.send`` -> Relay), so every send is
replay-safe by its idempotency key and Relay failures stay loud
(``MailError`` / ``MailConflict`` propagate; the ``cb_mail.deliver`` worker
raises on transport failure). No ``fail_silently`` path exists here.
"""

from __future__ import annotations

import logging

from community_base.mail.service import MailError
from django.conf import settings
from django.db import transaction

from course_management.mail_payloads import (
    registration_confirmation_course_context,
    registration_confirmation_urls,
    registration_email,
)
from course_management.package_mail import (
    PURPOSE_APPLICATION_APPROVED,
    PURPOSE_APPLICATION_REJECTED,
    mail_idempotency_key,
    send_package_mail,
)

logger = logging.getLogger(__name__)

#: The operator address that is always retained, even when the configured
#: operator list is empty or omits it.
DEFAULT_OPERATOR_EMAIL = "alexey@datatalks.club"

#: Django setting (also ``APPLICATION_NOTIFICATION_OPERATORS`` env var, see
#: ``website/settings/base.py``) holding the extra operator recipients.
OPERATOR_SETTING_NAME = "APPLICATION_NOTIFICATION_OPERATORS"

APPLICATION_CATEGORY = "email_course_updates"


def normalize_operator_email(value) -> str:
    return str(value or "").strip().lower()


def operator_recipients() -> list[str]:
    """Operator recipients: default plus configured, normalized and deduplicated."""

    configured = getattr(settings, OPERATOR_SETTING_NAME, None) or []
    if isinstance(configured, str):
        configured = configured.split(",")
    recipients: list[str] = []
    for candidate in [DEFAULT_OPERATOR_EMAIL, *configured]:
        normalized = normalize_operator_email(candidate)
        if normalized and normalized not in recipients:
            recipients.append(normalized)
    return recipients


def application_review_url(campaign) -> str:
    """Absolute operator link to the campaign's pending-review queue."""

    from course_management.public_urls import public_route_url

    base = public_route_url(
        "studio_courses_campaign_registrations",
        {"campaign_slug": campaign.slug},
    )
    return f"{base}?status=pending"


def recipient_name(user) -> str:
    """The greeting name of an operator's site account; empty when unknown."""

    if user is None:
        return ""
    return (user.get_full_name() or user.first_name or "").strip()


def validate_operator_recipients(recipients) -> None:
    """Fail a whole operator send before queueing anything.

    The same recipient rule ``community_base.mail.send`` enforces, checked up
    front so one bad address can neither half-notify nor fail silently.
    """

    for recipient in recipients:
        if not recipient or len(recipient) > 254 or "@" not in recipient:
            raise MailError(f"invalid operator recipient: {recipient!r}")


def _send_decision_mail(
    *,
    purpose: str,
    registration,
    context: dict[str, str],
    key_prefix: str,
):
    """Send a decision email once per (decision, registration), replaying any existing delivery.

    ``community_base.mail.send`` raises ``MailConflict`` if a repeated decision
    builds a different context hash or recipient/user than the original send
    (for example after a campaign's ``current_course`` changes or a course
    title is edited). Because the decision email for this registration and
    purpose was already recorded, replay that existing delivery instead of
    failing the review or nightly approval job.
    """

    from community_base.mail.models import EmailDelivery
    from community_base.mail.service import MailConflict

    key = mail_idempotency_key(key_prefix, str(registration.pk))
    try:
        return send_package_mail(
            purpose=purpose,
            to=registration_email(registration),
            context=context,
            idempotency_key=key,
            category=APPLICATION_CATEGORY,
            user=registration.user,
        )
    except MailConflict:
        existing = EmailDelivery.objects.filter(
            idempotency_key=key,
            purpose=purpose,
        ).first()
        if existing is None:
            raise
        logger.info(
            "application_decision_mail_already_sent",
            extra={
                "registration_id": registration.pk,
                "purpose": purpose,
                "delivery_id": str(existing.pk),
            },
        )
        return existing


def notify_application_approved(registration):
    """Email the applicant about an approval decision, once per decision."""

    from course_management.public_urls import public_route_url

    campaign = registration.campaign
    course = registration.course or campaign.current_course
    urls = registration_confirmation_urls(campaign, course)
    course_context = registration_confirmation_course_context(course)
    course_title = course_context["course_title"] or campaign.title
    return _send_decision_mail(
        purpose=PURPOSE_APPLICATION_APPROVED,
        registration=registration,
        context={
            "applicant_email": registration_email(registration),
            "course_title": course_title,
            "course_url": urls["course_url"] or urls["registration_url"],
            "login_url": public_route_url("login"),
        },
        key_prefix="application-approved",
    )


def notify_application_rejected(registration, *, cohort_full=False):
    """Email the applicant about a rejection decision, once per decision."""

    campaign = registration.campaign
    course = registration.course or campaign.current_course
    course_context = registration_confirmation_course_context(course)
    course_title = course_context["course_title"] or campaign.title
    context = {"course_title": course_title}
    if cohort_full:
        context["cohort_full_message"] = (
            "This cohort is full, so we can't offer you a place in this cohort."
        )
    return _send_decision_mail(
        purpose=PURPOSE_APPLICATION_REJECTED,
        registration=registration,
        context=context,
        key_prefix="application-rejected",
    )


_DECISION_SENDERS = {
    "approved": notify_application_approved,
    "rejected": notify_application_rejected,
}


@transaction.atomic
def review_registration(registration, decision, *, cohort_full=False):
    """Apply an operator approve/reject decision and notify the applicant.

    The status change and the applicant notification commit together, so a
    rollback sends nothing. Repeating the same decision replays the
    original delivery instead of sending twice; changing the decision
    sends under the other purpose/key. Returns
    ``(registration, decision_changed, delivery)``.
    """

    from courses.models.cohort import CourseRegistration

    valid = {
        CourseRegistration.Status.APPROVED,
        CourseRegistration.Status.REJECTED,
    }
    if decision not in valid:
        raise ValueError(f"decision must be approved or rejected, got {decision!r}")
    if cohort_full and decision != CourseRegistration.Status.REJECTED:
        raise ValueError("the cohort-full notice requires a rejection")
    # Same FOR UPDATE/outer-join constraint as the confirmation flow:
    # never ``select_related("course")`` on a locked query; ``campaign``
    # is non-nullable and stays prefetched.
    locked = (
        CourseRegistration.objects.select_for_update()
        .select_related("campaign")
        .get(pk=registration.pk)
    )
    changed = locked.status != decision
    if changed:
        locked.status = decision
        locked.save(update_fields=["status", "updated_at"])
    sender = _DECISION_SENDERS[decision]
    delivery = (
        notify_application_rejected(locked, cohort_full=True) if cohort_full else sender(locked)
    )
    if decision == CourseRegistration.Status.APPROVED:
        from event_registrants.signup_events import queue_signup_events

        queue_signup_events(locked, stage="approved")
    logger.info(
        "application %s reviewed as %s (changed=%s)",
        locked.pk,
        decision,
        changed,
    )
    return locked, changed, delivery
