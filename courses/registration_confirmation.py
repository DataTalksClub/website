"""Double opt-in email confirmation for course registrations.

Flow: a new registration is stored with ``email_confirmed=False`` and a
secret token. The confirmation email carries a confirm link with
that token; clicking it marks the registration confirmed. Tokens expire
after ``EMAIL_CONFIRMATION_TOKEN_TTL_DAYS``; resends are rate-limited by
a cooldown plus a per-registration cap.

Mirrors DataTalksClub/course-management-platform
``courses/registration_confirmation.py`` (CMP commit c2f7d87): same TTL
(7 days), same 60-second cooldown, same cap of 10 sends including the
initial message with a 24-hour reset, same idempotent confirm, same
signed management capability (which can resend/correct but never
confirms ownership — the email secret is never put in pending/profile
forms).
"""

from __future__ import annotations

import logging
import math
import secrets
from datetime import timedelta
from functools import partial

from django.core import signing
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

EMAIL_CONFIRMATION_TOKEN_TTL_DAYS = 7
EMAIL_CONFIRMATION_RESEND_COOLDOWN_SECONDS = 60
EMAIL_CONFIRMATION_MAX_RESENDS = 10


def generate_confirmation_token():
    return secrets.token_urlsafe(32)


def confirmation_token_expired(registration, now=None):
    """True when the registration's token is older than the TTL."""
    now = now or timezone.now()
    sent_at = registration.email_confirmation_sent_at
    if sent_at is None:
        return True
    age = now - sent_at
    return age.days >= EMAIL_CONFIRMATION_TOKEN_TTL_DAYS


def issue_confirmation_token(registration, now=None, *, save=True):
    """Assign a fresh token and stamp the send time (call before send).

    ``save=False`` only sets the fields, so a registration that is about to be
    inserted carries its token in the ``INSERT`` instead of a second
    ``UPDATE`` round trip (intake 488a5ac3).
    """
    now = now or timezone.now()
    if (
        registration.email_confirmation_sent_at is not None
        and now - registration.email_confirmation_sent_at >= timedelta(days=1)
    ):
        registration.email_confirmation_resend_count = 0
    registration.email_confirmation_token = generate_confirmation_token()
    registration.email_confirmation_sent_at = now
    registration.email_confirmation_resend_count = (
        registration.email_confirmation_resend_count or 0
    ) + 1
    if not save:
        return registration
    registration.save(
        update_fields=[
            "email_confirmation_token",
            "email_confirmation_sent_at",
            "email_confirmation_resend_count",
        ]
    )
    return registration


def mark_registration_confirmed(registration, now=None):
    """Mark a registration confirmed; idempotent."""
    now = now or timezone.now()
    if registration.email_confirmed:
        return False
    registration.email_confirmed = True
    registration.email_confirmation_confirmed_at = now
    registration.save(
        update_fields=[
            "email_confirmed",
            "email_confirmation_confirmed_at",
        ]
    )
    return True


def resend_cooldown_remaining_seconds(registration, now=None):
    now = now or timezone.now()
    sent_at = registration.email_confirmation_sent_at
    if sent_at is None:
        return 0
    elapsed = (now - sent_at).total_seconds()
    remaining = EMAIL_CONFIRMATION_RESEND_COOLDOWN_SECONDS - elapsed
    return max(0, math.ceil(remaining))


def resend_allowed(registration, now=None):
    """(allowed, reason) rate-limit check for confirmation resends."""
    if registration.email_confirmed:
        return False, "already_confirmed"
    now = now or timezone.now()
    recent = (
        registration.email_confirmation_sent_at is not None
        and now - registration.email_confirmation_sent_at < timedelta(days=1)
    )
    if recent and (registration.email_confirmation_resend_count or 0) >= (
        EMAIL_CONFIRMATION_MAX_RESENDS
    ):
        return False, "too_many_resends"
    remaining = resend_cooldown_remaining_seconds(registration, now=now)
    if remaining > 0:
        return False, f"cooldown_{remaining}s"
    return True, ""


@transaction.atomic
def confirm_registration_by_token(model_class, token, now=None):
    """Confirm a registration by token.

    Returns (registration_or_None, outcome) where outcome is one of
    "confirmed", "already_confirmed", "expired", "invalid".
    """
    now = now or timezone.now()
    token = (token or "").strip()
    if not token:
        return None, "invalid"
    try:
        # Lock the row without joining the nullable ``course`` relation:
        # PostgreSQL rejects ``SELECT ... FOR UPDATE`` over the outer join
        # that ``select_related("course")`` generates ("FOR UPDATE cannot be
        # applied to the nullable side of an outer join"), while SQLite
        # silently accepts it. ``campaign`` is non-nullable (inner join),
        # so it stays prefetched; ``course`` loads lazily below instead.
        registration = (
            model_class.objects.select_for_update()
            .select_related("campaign")
            .get(email_confirmation_token=token)
        )
    except model_class.DoesNotExist:
        return None, "invalid"
    if registration.email_confirmed:
        return registration, "already_confirmed"
    if confirmation_token_expired(registration, now=now):
        return registration, "expired"
    mark_registration_confirmed(registration, now=now)
    from courses.services.cross_sell import cascade_confirmation
    from event_registrants.signup_events import (
        queue_signup_events,
        queue_signup_events_for_ids,
    )

    cascaded_ids = list(
        model_class.objects.filter(
            referred_by=registration,
            email_normalized=registration.email_normalized,
            email_confirmed=False,
        ).values_list("pk", flat=True)
    )
    # One-click suggestions taken on the success page share this address
    # and send no email of their own: this link confirms them too.
    cascade_confirmation(registration, now=now)
    # A confirmed signup joins its cohort's kickoff and series events (an
    # application only once approved -- see ``review_registration``).
    queue_signup_events(registration, stage="confirmed")
    queue_signup_events_for_ids(cascaded_ids, stage="confirmed")
    from courses.services.registration_flow import confirm_registration_newsletter

    # The same click confirms the newsletter box ticked on that registration.
    confirm_registration_newsletter(registration, now=now)
    if registration.accepted_newsletter:
        from courses.services.registration_contacts import queue_registration_contacts

        # The push queued at submit skipped the unconfirmed address.
        transaction.on_commit(
            partial(queue_registration_contacts, registration.pk, stage="confirmed")
        )
    return registration, "confirmed"


def user_unconfirmed_registrations(user, course=None):
    """A signed-in member's registrations still waiting for the confirm link.

    Matched by account or normalized email, optionally for one cohort
    (``registration.course`` or the campaign's ``current_course``); mirror of
    CMP 972b661, the banner on the cohort page and the course list.
    """

    if user is None or not getattr(user, "is_authenticated", False):
        return []
    from core.request_cache import current_memo
    from courses.services.viewer_state import viewer_registrations

    if current_memo() is not None:
        unconfirmed = [
            reg
            for reg in viewer_registrations(user)
            if not reg.email_confirmed
            and (
                course is None
                or reg.course_id == course.pk
                or (reg.campaign is not None and reg.campaign.current_course_id == course.pk)
            )
        ]
        unconfirmed.sort(key=lambda reg: reg.created_at, reverse=True)
        return unconfirmed

    from django.db.models import Q

    from courses.models.cohort import CourseRegistration

    email_normalized = (getattr(user, "email", "") or "").strip().lower()
    identity = Q(user=user)
    if email_normalized:
        identity |= Q(email_normalized=email_normalized)
    registrations = (
        CourseRegistration.objects.filter(identity, email_confirmed=False)
        .select_related("campaign", "course")
        .order_by("-created_at")
    )
    if course is not None:
        registrations = registrations.filter(Q(course=course) | Q(campaign__current_course=course))
    return list(registrations)


MANAGEMENT_TOKEN_SALT = "registration-email-management"


def management_token(registration):
    """Browser capability to resend/correct, never to confirm ownership."""
    return signing.dumps(
        [registration.pk, registration.email_normalized],
        salt=MANAGEMENT_TOKEN_SALT,
    )


def managed_registration(model_class, token):
    try:
        pk, email = signing.loads(token, salt=MANAGEMENT_TOKEN_SALT, max_age=7 * 24 * 60 * 60)
    except (signing.BadSignature, ValueError, TypeError):
        return None
    return (
        # Same FOR UPDATE/outer-join constraint as
        # ``confirm_registration_by_token``: never ``select_related("course")``
        # on a locked query; ``campaign`` is non-nullable and stays prefetched.
        model_class.objects.select_for_update()
        .select_related("campaign")
        .filter(pk=pk, email_normalized=email)
        .first()
    )


# -- durable confirmation send (intake 1c6399a0) ------------------------------

#: The job that sends a re-issued confirmation email after the request.
CONFIRMATION_SEND_HANDLER = "courses.registration_confirmation_send"
CONFIRMATION_SEND_MAX_ATTEMPTS = 10


def confirmation_token_generation(token):
    """The short token hash the mail idempotency key already carries."""

    import hashlib

    return hashlib.sha256((token or "").encode()).hexdigest()[:24]


def queue_confirmation_send(registration):
    """Hand a re-issued confirmation email to one durable job.

    Resend, fix-email and public recovery used to send in ``on_commit``
    inside the request: the mail context reads, the ``EmailDelivery`` row,
    its deliver intent and their own transaction, ~10 sequential primary
    round trips (intake 1c6399a0). One intent written in the caller's
    transaction now carries the send: it commits with the new token, so a
    crash after commit cannot lose the email, and the mail idempotency key
    (registration + token generation) is unchanged, so a retried job never
    sends twice.  If the intent cannot be written, the old after-commit send
    still runs, so the member gets the email either way.
    """

    from community_base.jobs import dispatch_after_commit

    generation = confirmation_token_generation(registration.email_confirmation_token)
    # No extra savepoint around the dispatch: its INSERT already runs in
    # get_or_create's own savepoint, so a failed write leaves the caller's
    # transaction usable for the fallback below.
    try:
        dispatch_after_commit(
            CONFIRMATION_SEND_HANDLER,
            f"registration-confirmation-send:{registration.pk}:{generation}",
            {"registration_id": registration.pk, "generation": generation},
            max_attempts=CONFIRMATION_SEND_MAX_ATTEMPTS,
        )
    except Exception:
        logger.exception(
            "registration_confirmation_dispatch_failed",
            extra={"registration_id": registration.pk},
        )
        transaction.on_commit(partial(_send_confirmation_now, registration))


def _send_confirmation_now(registration):
    from course_management.package_mail import send_registration_confirmation_mail

    send_registration_confirmation_mail(registration)


def run_confirmation_send(registration_id, generation):
    """The job half of ``queue_confirmation_send``.

    Sends the confirmation email for the token generation that was issued.
    Skipped when the registration is gone, already confirmed (the email
    would ask to confirm what is confirmed), or its token was re-issued
    again meanwhile: that newer token has its own job, and this one's link
    would no longer work.
    """

    from courses.models.cohort import CourseRegistration

    registration = (
        CourseRegistration.objects.select_related(
            "campaign__current_course", "course__course", "user"
        )
        .filter(pk=registration_id)
        .first()
    )
    if registration is None or registration.email_confirmed:
        return "skipped"
    if confirmation_token_generation(registration.email_confirmation_token) != generation:
        return "superseded"
    _send_confirmation_now(registration)
    return "sent"
