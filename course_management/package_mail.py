"""Sending the DTC mail purposes through the package mail app (D1.2b).

The five purposes D1.2a committed as ``email_templates/`` are sent through
``community_base.mail.send`` with the idempotency keys the Datamailer
outbox used, so a replay of the same business event returns the original
``EmailDelivery`` instead of sending twice. Before D1.2ca the Datamailer kept serving
the legacy non-purpose flows (submission confirmations, score and
peer-review notifications) until D1.2c retires it; only the five purposes
moved here.
"""

from __future__ import annotations

import logging
import re

from community_base.mail import send as package_send
from django.db import DEFAULT_DB_ALIAS, connections, transaction

logger = logging.getLogger(__name__)

PURPOSE_REGISTRATION_CONFIRMATION = "course-registration-confirmation"
PURPOSE_REGISTRATION_DIGEST_OPERATOR = "registration-digest-operator"
PURPOSE_APPLICATION_APPROVED = "application-approved"
PURPOSE_APPLICATION_REJECTED = "application-rejected"
PURPOSE_DEADLINE_REMINDER = "deadline-reminder"
PURPOSE_ENROLLMENT_CONFIRMATION = "enrollment-confirmation"
PURPOSE_CERTIFICATE_READY = "certificate-ready"
PURPOSE_SLACK_ACCESS = "slack-access"

#: The package validates keys with ``^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$``.
#: The outbox keys already fit that shape; the builder exists so composed
#: keys (event key + member source key) stay inside the 200-character cap
#: no matter how long the business identifiers grow.
_IDEMPOTENCY_KEY_FORBIDDEN = re.compile(r"[^A-Za-z0-9._:-]+")
MAX_IDEMPOTENCY_KEY_LENGTH = 200


def mail_idempotency_key(*parts: str) -> str:
    key = ":".join(part for part in parts if part)
    key = _IDEMPOTENCY_KEY_FORBIDDEN.sub("-", key)
    return key[:MAX_IDEMPOTENCY_KEY_LENGTH]


def send_package_mail(
    *,
    purpose: str,
    to: str,
    context: dict,
    idempotency_key: str,
    category: str = "",
    user=None,
    sender: str | None = None,
    extra: dict | None = None,
):
    """Record one durable package delivery, replay-safe by key.

    ``sender`` is a Relay sender id of the site's client (``None`` keeps the
    client's default); ``extra`` carries transport options such as
    ``reply_to``.

    The package requires an active transaction; flows that call this from
    an ``on_commit`` callback run outside one, so the adapter opens its
    own. Transport failures are not possible here - the delivery is
    durable and the ``cb_mail.deliver`` job carries the Relay contact -
    so a raised error means a programming error or a key conflict, and
    the studio delivery views are the audit surface.
    """

    if connections[DEFAULT_DB_ALIAS].in_atomic_block:
        return package_send(
            purpose=purpose,
            to=to,
            context=context,
            idempotency_key=idempotency_key,
            category=category,
            user=user,
            sender=sender,
            extra=extra,
        )
    with transaction.atomic():
        return package_send(
            purpose=purpose,
            to=to,
            context=context,
            idempotency_key=idempotency_key,
            category=category,
            user=user,
            sender=sender,
            extra=extra,
        )


def _registration_verify_email_prompt(registration, email: str) -> str:
    """The "one last step" verify-your-email paragraph, or "" if none is due.

    Course registration is a pragmatic slice of #243 (see
    ``accounts.services.email_verification``): a registrant with no account
    (the un-gated anonymous path) or an already-verified account address gets
    nothing extra here, and this is folded into the one confirmation email
    the flow already sends rather than a second, separate verification send.
    """

    if registration.user_id is None:
        return ""

    from accounts.services.email_verification import (
        is_account_email_verified,
        registration_verification_url,
    )

    if is_account_email_verified(registration.user, email):
        return ""

    verify_url = registration_verification_url(registration.user, email)
    return (
        "One last step: verify your email so we can email you when the "
        f"course starts. [Verify your email]({verify_url})"
    )


def _registration_suggested_courses(registration):
    """The "You might also like" markdown block; empty when none apply."""

    from courses.services.cross_sell import email_suggestions_markdown

    try:
        return email_suggestions_markdown(registration)
    except Exception:
        # Suggestions are a bonus: never let them block the confirmation.
        logger.exception("registration_suggestions_failed registration_id=%s", registration.pk)
        return ""


def send_registration_confirmation_mail(registration):
    """Confirm a course registration through the package (D1.2b).

    Replaces the Datamailer transactional send and keeps its
    ``email_course_updates`` preference category. The idempotency key is
    ``registration-confirmation:<pk>`` for the first send and gains a
    hashed token generation on every re-issue (mirror of CMP c2f7d87),
    so a resend/fix-email gets a fresh Relay delivery while retrying the
    same generation keeps its key; legacy tokenless deliveries keep the
    original key shape.

    Relay rejects an empty string for any name in the template's
    ``required_context``. A registration's ``course`` is nullable and its
    cohort may announce no start date yet, so the course context falls
    back to the campaign's ``current_course`` and then to the campaign
    itself (title, registration page); only ``start_date`` and
    ``verify_email_prompt`` may stay empty, and the template declares
    exactly those two optional.

    Callers issue a fresh token before queueing the send (registration,
    resend, fix-email and public recovery all do): a tokenless send would
    carry an empty ``confirmation_url``, which the template requires.

    Application-style campaigns (``requires_approval``) get the pending
    paragraph: the email says the application waits for review and that
    the applicant will get an email after review, instead of implying
    acceptance. Open campaigns keep the current "you're registered"
    wording. The ``requires_approval`` flag is block-tag-only context
    (the template's ``{% if %}``), so the required placeholder set is
    unchanged.  MediaGen's next-edition sign-up (its campaign promotes no
    cohort, ``registration_flow.notify_only_sign_up``) gets neither: the
    same block-tag-only ``notify_only`` flag selects it.
    """

    import hashlib

    from course_management.mail_payloads import (
        registration_confirmation_course_context,
        registration_confirmation_urls,
        registration_email,
    )
    from courses.services.registration_flow import notify_only_sign_up

    email = registration_email(registration)
    if not email:
        return None

    campaign = registration.campaign
    notify_only = notify_only_sign_up(campaign, registration)
    course = registration.course or campaign.current_course
    token = getattr(registration, "email_confirmation_token", "") or ""
    urls = registration_confirmation_urls(campaign, course, token=token)
    course_context = registration_confirmation_course_context(course)
    course_title = course_context["course_title"] or campaign.title or "DataTalks.Club course"
    key_parts = ["registration-confirmation", str(registration.pk)]
    if token:
        generation = hashlib.sha256(token.encode()).hexdigest()[:24]
        key_parts.append(generation)
    from django.conf import settings as django_settings

    from courses.views.registration_form import campaign_requires_approval

    return send_package_mail(
        purpose=PURPOSE_REGISTRATION_CONFIRMATION,
        to=email,
        context={
            "course_title": course_title,
            "course_url": urls["course_url"] or urls["registration_url"],
            # Next-edition interest promises no date.
            "start_date": "" if notify_only else course_context["course_start_date"],
            "campaign_title": campaign.title,
            "profile_url": urls["profile_url"],
            "confirmation_url": urls["confirmation_url"],
            "verify_email_prompt": _registration_verify_email_prompt(registration, email),
            "requires_approval": campaign_requires_approval(campaign),
            "notify_only": notify_only,
            "suggested_courses": _registration_suggested_courses(registration),
        },
        idempotency_key=mail_idempotency_key(*key_parts),
        category="email_course_updates",
        user=registration.user,
        extra=(
            {"reply_to": django_settings.SITE_CONTACT_EMAIL}
            if getattr(django_settings, "SITE_CONTACT_EMAIL", "")
            else None
        ),
    )


def send_enrollment_confirmation_mail(enrollment):
    """Confirm an enrollment through the package (D1.2b).

    Replaces the enrollment member-upsert outbox event: the enrollment
    itself is the replay boundary, so the key is derived from it. The
    Datamailer never sent an enrollment confirmation; this purpose is new.
    It is an explicit effect of a live learner enrollment, scheduled on
    commit by ``courses.services.enrollment`` (#460). Creating an
    ``Enrollment`` row does not send it, so historical imports send nothing.
    """

    course = enrollment.course
    student = enrollment.student
    raw_email = student.email or ""
    email = raw_email.strip().lower()
    if not email:
        return None
    return send_package_mail(
        purpose=PURPOSE_ENROLLMENT_CONFIRMATION,
        to=email,
        context={
            "course_title": course.title,
            "cohort_name": cohort_display_name(course),
            "course_url": cohort_public_url(course),
        },
        idempotency_key=mail_idempotency_key(
            "enrollment-confirmation",
            str(enrollment.pk),
        ),
        category="email_course_updates",
        user=student,
    )


def send_deadline_reminder_mail(event, member, user=None):
    """Remind one learner about one deadline through the package (D1.2b).

    Replaces the transient recipient-list campaign: the reminder event
    identifies the deadline window and each member one learner, so the
    replay key is the event key plus the member source key. The member
    metadata carries the deadline formatted in the learner's own
    timezone, which the event-level context cannot know.
    """

    context = event.send_payload["context"]
    metadata = member.get("metadata") or {}
    return send_package_mail(
        purpose=PURPOSE_DEADLINE_REMINDER,
        to=member["email"],
        context={
            "course_title": context["course_title"],
            "course_url": context["action_url"],
            "deadline": metadata.get("deadline_at") or context["deadline_at"],
        },
        idempotency_key=mail_idempotency_key(
            event.key,
            member.get("source_object_key", ""),
        ),
        category="email_deadline_reminders",
        user=user,
    )


def send_certificate_ready_mail(enrollment):
    """Tell a graduate their certificate is ready (D1.2b).

    Replaces the Datamailer transactional availability notification and
    keeps its idempotency key ``certificate-available:<enrollment pk>``.
    """

    from course_management.mail_payloads import (
        certificate_availability_urls,
    )

    raw_email = enrollment.student.email or ""
    email = raw_email.strip().lower()
    certificate_url = (enrollment.certificate_url or "").strip()
    if not email or not certificate_url:
        return None
    urls = certificate_availability_urls(enrollment)
    return send_package_mail(
        purpose=PURPOSE_CERTIFICATE_READY,
        to=email,
        context={
            "course_title": enrollment.course.title,
            "certificate_url": urls["certificate_page_url"],
        },
        idempotency_key=mail_idempotency_key(
            "certificate-available",
            str(enrollment.pk),
        ),
        category="email_course_updates",
        user=enrollment.student,
    )


def cohort_display_name(cohort) -> str:
    identifier = getattr(cohort, "identifier", "") or ""
    if identifier:
        return f"{cohort.title} ({identifier})"
    return cohort.title


def cohort_public_url(cohort) -> str:
    from course_management.public_urls import (
        cohort_route_kwargs,
        public_route_url,
    )

    return public_route_url("cohort", cohort_route_kwargs(cohort))
