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


def confirm_registration_by_token(model_class, token, now=None):
    """Confirm a registration by token.

    Returns (registration_or_None, outcome) where outcome is one of
    "confirmed", "already_confirmed", "expired", "invalid".

    The confirm link is a ``GET``, so the plain lookup below reads the local
    standby.  A repeat click on a confirmed address ends there with no
    round trip to the primary.  A first click writes only what the page and
    the enrollment depend on (one conditional ``UPDATE`` per row plus one
    durable follow-up intent, intake 8fe34533); a click the standby cannot
    settle (unknown token, expired, or a row that changed under it) takes the
    locked path on the primary, which decides exactly as before.
    """

    now = now or timezone.now()
    token = (token or "").strip()
    if not token:
        return None, "invalid"
    seen = _standby_lookup(model_class, token)
    if seen is not None:
        # A confirmed row never goes back to unconfirmed and keeps its token
        # (resend and fix-email refuse a confirmed registration).
        if seen.email_confirmed:
            return seen, "already_confirmed"
        if not confirmation_token_expired(seen, now=now) and _confirm_seen(
            model_class, seen, token, now
        ):
            return seen, "confirmed"
    return _confirm_locked(model_class, token, now)


def _standby_lookup(model_class, token):
    """The row as the standby has it (no lock, no transaction).

    The campaign's current cohort and its family ride in the same read: the
    signed-in confirm page builds its invite link from them (intake 59a84e14).
    """

    return (
        model_class.objects.select_related("campaign__current_course__course")
        .filter(email_confirmation_token=token)
        .first()
    )


def _confirm_seen(model_class, registration, token, now):
    """Flip the row the standby showed; False when the primary disagrees.

    The ``UPDATE`` matches only while the row still carries this token and is
    unconfirmed, so a concurrent click or a re-issued token updates nothing
    and the caller falls back to the locked path.
    """

    with transaction.atomic():
        updated = model_class.objects.filter(
            pk=registration.pk,
            email_confirmation_token=token,
            email_confirmed=False,
        ).update(email_confirmed=True, email_confirmation_confirmed_at=now)
        if not updated:
            return False
        _confirmed(model_class, registration, now)
    return True


def confirm_existing_member_registration(registration, user):
    """Resolve a pending signup when its account email already has proof."""
    from allauth.account.models import EmailAddress
    from django.db.models import Exists, OuterRef

    from accounts.services.email_verification import is_account_email_verified
    from courses.models.cohort import CourseRegistration

    email = (user.email or "").strip().lower() if user is not None else ""
    if (
        registration.email_confirmed
        or user is None
        or registration.user_id != user.pk
        or not email
        or email != registration.email_normalized
        or not is_account_email_verified(user, email)
    ):
        return False
    proof = EmailAddress.objects.filter(
        user_id=OuterRef("user_id"), email__iexact=email, verified=True
    )
    with transaction.atomic():
        now = timezone.now()
        updated = CourseRegistration.objects.filter(
            Exists(proof),
            pk=registration.pk,
            user_id=user.pk,
            email_normalized=email,
            email_confirmed=False,
        ).update(email_confirmed=True, email_confirmation_confirmed_at=now)
        if not updated:
            return False
        row = (
            registration
            if isinstance(registration, CourseRegistration)
            else CourseRegistration.objects.get(pk=registration.pk)
        )
        _confirmed(CourseRegistration, row, now)
        registration.email_confirmed = True
    return True


def _confirmed(model_class, registration, now):
    """What both confirm paths do once the row is flipped, in its transaction.

    The flip is a queryset ``UPDATE``, so no ``post_save`` is sent; its only
    receivers are global.  The TTL caches keyed on registrations are cleared
    here, as is the member's cached home, so the member's next page reads the
    confirmed row.  The public-count
    mark (a write to the page-cache table, three primary statements after
    commit; counts may lag up to ``COUNT_FRESHNESS_SECONDS`` by design) always
    goes to the follow-up job, never the request thread.
    """

    from core.ttl_cache import invalidate_ttl_caches_for_model
    from courses.services.learner_state import bump_learner_state
    from courses.services.member_home_cache import forget_member_home

    registration.email_confirmed = True
    registration.email_confirmation_confirmed_at = now
    invalidate_ttl_caches_for_model(model_class)
    # The member's cached home (intake 7e1c92f6): now and after commit.  The
    # cross-sell cascade below flips rows of the same address and account.
    forget_member_home(registration.user_id)
    # The learner's shared value holds the same rows: same retirement.
    bump_learner_state(
        user_ids=[registration.user_id],
        emails=[registration.email_normalized],
    )
    _after_confirm(registration, now)


@transaction.atomic
def _confirm_locked(model_class, token, now):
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
    # The row is locked, so the plain UPDATE cannot race; same flip and
    # follow-ups as the fast path (no save(), so no count mark on the request).
    model_class.objects.filter(pk=registration.pk).update(
        email_confirmed=True, email_confirmation_confirmed_at=now
    )
    _confirmed(model_class, registration, now)
    return registration, "confirmed"


def _after_confirm(registration, now):
    """What must commit with the confirmation; the rest goes to one job.

    One-click suggestions taken on the success page share this address and
    send no email of their own: this link confirms them too, in the same
    transaction.  Event seats, the newsletter consent and the contacts push
    used to run here as well -- a dozen sequential primary statements and two
    extra after-commit transactions (intake 8fe34533) -- and now run in the
    ``courses.registration_confirmed`` job, written in this transaction so a
    crash after commit cannot lose them.  The job also confirms the address
    itself and every other registration waiting on it (intake 196ce58e), so
    every first click writes one.  It also carries the public-count mark.
    """

    from courses.services.cross_sell import cascade_confirmation

    cascade_confirmation(registration, now=now)
    queue_confirmed_followups(registration)


# -- confirmation follow-ups (intake 8fe34533) ---------------------------------

CONFIRMED_FOLLOWUPS_HANDLER = "courses.registration_confirmed"
CONFIRMED_FOLLOWUPS_MAX_ATTEMPTS = 10


def queue_confirmed_followups(registration):
    """One durable intent for the work the confirmation page does not show.

    No extra savepoint around the dispatch: its INSERT already runs in
    get_or_create's own savepoint (see ``queue_confirmation_send``).  If the
    intent cannot be written, the follow-ups run after commit in this
    process, as they did before, so nothing is lost either way.
    """

    from community_base.jobs import dispatch_after_commit

    try:
        dispatch_after_commit(
            CONFIRMED_FOLLOWUPS_HANDLER,
            f"registration-confirmed:{registration.pk}",
            {"registration_id": registration.pk},
            max_attempts=CONFIRMED_FOLLOWUPS_MAX_ATTEMPTS,
        )
    except Exception:
        logger.exception(
            "registration_confirmed_dispatch_failed",
            extra={"registration_id": registration.pk},
        )
        transaction.on_commit(partial(run_confirmed_followups, registration.pk))


def run_confirmed_followups(registration_id):
    """The job half of a confirm click; safe to run again.

    Confirms the address, and with it every other registration and sign-up
    still waiting on it (intake 196ce58e, each confirmed one gets this job
    too).  Seats the confirmed signup (and the one-click registrations this
    click cascaded, recognised by the same confirmation time) in its cohort's
    events, confirms the newsletter box ticked on the registration, queues
    the contacts push the submit-time push skipped, and marks public counts
    changed for the anonymous page cache.  Every step is idempotent: the
    address is confirmed once and a confirmed registration is never
    cascaded again, the signup-event and contacts jobs are keyed per stage,
    the newsletter consent is recorded only while the account has none, and
    the count mark is a timestamp.
    """

    from core.page_cache import note_model_write
    from courses.models.cohort import CourseRegistration
    from courses.services import email_verification
    from courses.services.registration_flow import confirm_registration_newsletter
    from event_registrants.signup_events import (
        queue_signup_events,
        queue_signup_events_for_ids,
    )

    with transaction.atomic():
        registration = (
            CourseRegistration.objects.select_related("user").filter(pk=registration_id).first()
        )
        if registration is None or not registration.email_confirmed:
            return "skipped"
        confirmed_at = registration.email_confirmation_confirmed_at
        email_verification.confirm_address(
            registration.email_normalized,
            method=email_verification.EmailVerification.Method.REGISTRATION_LINK,
            now=confirmed_at,
            exclude_registration_id=registration.pk,
        )
        note_model_write(CourseRegistration)
        cascaded_ids = []
        if confirmed_at is not None:
            cascaded_ids = list(
                CourseRegistration.objects.filter(
                    referred_by=registration,
                    email_normalized=registration.email_normalized,
                    email_confirmed=True,
                    email_confirmation_confirmed_at=confirmed_at,
                ).values_list("pk", flat=True)
            )
        # A confirmed signup joins its cohort's kickoff and series events (an
        # application only once approved -- see ``review_registration``).
        queue_signup_events(registration, stage="confirmed")
        queue_signup_events_for_ids(cascaded_ids, stage="confirmed")
        # The same click confirms the newsletter box ticked on that registration.
        confirm_registration_newsletter(registration, now=confirmed_at)
        if registration.accepted_newsletter:
            from courses.services.registration_contacts import queue_registration_contacts

            # The push queued at submit skipped the unconfirmed address.  After
            # commit, behind the consent push above, in the order the request
            # used to run them.
            transaction.on_commit(
                partial(queue_registration_contacts, registration.pk, stage="confirmed")
            )
    return "done"


def user_unconfirmed_registrations(user, course=None):
    """A signed-in member's registrations still waiting for the confirm link.

    Matched by account or normalized email, optionally for one cohort
    (``registration.course`` or the campaign's ``current_course``); mirror of
    CMP 972b661, the banner on the cohort page and the course list.
    """

    if user is None or not getattr(user, "is_authenticated", False):
        return []
    from courses.services.learner_state import learner_value_active

    if learner_value_active():
        from courses.services.learner_state import learner_registrations

        unconfirmed = [
            reg
            for reg in learner_registrations(user)
            if not reg.email_confirmed
            and (
                course is None
                or reg.course_id == course.pk
                or reg.campaign_current_course_id == course.pk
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
    from courses.services.email_verification import note_request_sent

    if registration.user_id and confirm_existing_member_registration(
        registration, registration.user
    ):
        return "confirmed"
    send_registration_confirmation_mail(registration)
    # A fresh link is out: registrations in the next day wait on it.
    note_request_sent(registration.email_normalized)
    return "sent"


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
    return _send_confirmation_now(registration)
