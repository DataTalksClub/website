"""Email is the course-registration verification identity (intake 196ce58e).

Every registration path asks this module one question while it holds the
address's row lock (``lock_address``):

* the address is **confirmed** -- register at once, no confirmation email;
* a confirmation request went out for it within ``REQUEST_WINDOW`` -- register
  and wait on that email, send nothing new (``AWAITING``);
* otherwise -- send the confirmation email and stamp the request.

A click on any of our confirmation links calls ``confirm_address``: the
address is marked confirmed, and every registration and new-visitor sign-up
still waiting on it is confirmed with the usual course side effects (event
seats, newsletter consent, the contacts push, the "you're registered" email
for a sign-up).

Website event registration is the same first touch (intake 223bd9d8): an
event seat for an unconfirmed address waits in ``pending_verification`` and
its only email is the confirmation link; the event link confirms the address
here too, and any confirmation click confirms the address's waiting event
seats (``confirm_event_seat``), so one click is enough across events and
courses.  Until then nothing else goes out: no "you're registered" email, no
reminders, no newsletter activation.  Lock order is always the address row first, then any
registration or pending row, so two clicks, a click and a registration, or a
click and its follow-up job never deadlock.

Confirming an address never signs anyone in and never links an account: the
new-visitor flow keeps its own rule (only a newly created account is signed
in, on the clicking device).
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.db import transaction
from django.db.models import Exists
from django.utils import timezone

from courses.models.email_verification import EmailVerification

logger = logging.getLogger(__name__)

#: One confirmation email per address per day while it stays unconfirmed; a
#: later registration within the window waits on that email instead.
REQUEST_WINDOW = timedelta(days=1)

CONFIRMED = "confirmed"
AWAITING = "awaiting"
REQUEST = "request"


def normalized(email: str) -> str:
    return (email or "").strip().lower()


def lock_address(email: str) -> EmailVerification:
    """The address's row, locked for this transaction (created when missing).

    One statement (``INSERT ... ON CONFLICT DO UPDATE ... RETURNING``), matching
    :func:`claim`: creates the row if missing, or takes the same row lock on
    the existing row without a second round trip.
    """

    from django.db import connection

    email = normalized(email)
    now = timezone.now()
    ops = connection.ops
    table = ops.quote_name(EmailVerification._meta.db_table)
    stamped = ops.adapt_datetimefield_value(now)
    upsert = (
        f"INSERT INTO {table} "
        "(email_normalized, requested_at, confirmed_at, confirmed_by, created_at, updated_at) "
        "VALUES (%s, NULL, NULL, '', %s, %s) "
        "ON CONFLICT (email_normalized) DO UPDATE SET "
        f"email_normalized = {table}.email_normalized "
        "RETURNING id, requested_at, confirmed_at, confirmed_by, created_at, updated_at"
    )
    with connection.cursor() as cursor:
        cursor.execute(upsert, [email, stamped, stamped])
        pk, requested_at, confirmed_at, confirmed_by, created_at, updated_at = cursor.fetchone()
    row = EmailVerification(
        id=pk,
        email_normalized=email,
        requested_at=_aware(requested_at),
        confirmed_at=_aware(confirmed_at),
        confirmed_by=confirmed_by or "",
        created_at=_aware(created_at),
        updated_at=_aware(updated_at),
    )
    row._state.adding = False
    row._state.db = "default"
    return row


def is_confirmed(email: str) -> bool:
    email = normalized(email)
    if not email:
        return False
    return EmailVerification.objects.filter(
        email_normalized=email, confirmed_at__isnull=False
    ).exists()


def claim(email: str, now=None) -> tuple[EmailVerification, str]:
    """Lock the address and decide what a new registration does about its email.

    Returns ``(row, decision)``.  A ``REQUEST`` decision is already stamped on
    the row (the caller sends the email in the same transaction).  One
    statement whatever the state (intake 921b7eb3): an ``INSERT ... ON
    CONFLICT DO UPDATE ... RETURNING`` creates the row with the stamp, or
    locks the known row and stamps it only when it is unconfirmed and its
    last request is older than ``REQUEST_WINDOW``.  The upsert takes the same
    row lock the locked read did (a concurrent first insert is waited out),
    so two registrations for one address still never both mail: the second
    sees the first one's stamp and waits on its email.
    """

    from django.db import connection

    now = now or timezone.now()
    email = normalized(email)
    ops = connection.ops
    table = ops.quote_name(EmailVerification._meta.db_table)
    stamped = ops.adapt_datetimefield_value(now)
    stale_before = ops.adapt_datetimefield_value(now - REQUEST_WINDOW)
    stale = (
        f"{table}.confirmed_at IS NULL AND "
        f"({table}.requested_at IS NULL OR {table}.requested_at <= %s)"
    )
    upsert = (
        f"INSERT INTO {table} "
        "(email_normalized, requested_at, confirmed_at, confirmed_by, created_at, updated_at) "
        "VALUES (%s, %s, NULL, '', %s, %s) "
        "ON CONFLICT (email_normalized) DO UPDATE SET "
        f"requested_at = CASE WHEN {stale} THEN excluded.requested_at "
        f"ELSE {table}.requested_at END, "
        f"updated_at = CASE WHEN {stale} THEN excluded.updated_at "
        f"ELSE {table}.updated_at END "
        "RETURNING id, requested_at, confirmed_at, confirmed_by, created_at, updated_at"
    )
    params = [email, stamped, stamped, stamped, stale_before, stale_before]
    with connection.cursor() as cursor:
        cursor.execute(upsert, params)
        pk, requested_at, confirmed_at, confirmed_by, created_at, updated_at = cursor.fetchone()
    row = EmailVerification(
        id=pk,
        email_normalized=email,
        requested_at=_aware(requested_at),
        confirmed_at=_aware(confirmed_at),
        confirmed_by=confirmed_by or "",
        created_at=_aware(created_at),
        updated_at=_aware(updated_at),
    )
    row._state.adding = False
    row._state.db = "default"
    if row.confirmed_at is not None:
        return row, CONFIRMED
    if row.requested_at == now:
        return row, REQUEST
    return row, AWAITING


def _aware(value):
    # SQLite hands RETURNING datetimes back as text; PostgreSQL as datetimes.
    from datetime import UTC

    from django.utils.dateparse import parse_datetime

    if isinstance(value, str):
        value = parse_datetime(value)
    if value is not None and timezone.is_naive(value):
        value = timezone.make_aware(value, UTC)
    return value


def note_requested(row: EmailVerification, now=None) -> None:
    """Stamp the request on the locked row (the caller sends the email)."""

    row.requested_at = now or timezone.now()
    row.save(update_fields=["requested_at", "updated_at"])


def note_request_sent(email: str, now=None) -> None:
    """Stamp a re-sent confirmation email outside any registration lock.

    Resend, fix-email and recovery send from a job after commit, where no
    registration row is locked, so taking the address lock here keeps the
    address-first lock order.
    """

    email = normalized(email)
    if not email:
        return
    with transaction.atomic():
        row = lock_address(email)
        if row.confirmed_at is None:
            note_requested(row, now)


def confirm_address(
    email: str,
    *,
    method: str,
    now=None,
    exclude_registration_id: int | None = None,
    exclude_pending_id: int | None = None,
    exclude_seat_id=None,
) -> dict:
    """Mark the address confirmed and confirm everything waiting on it.

    Returns ``{"registrations": [...ids], "pendings": [...ids]}`` of what this
    call confirmed besides the excluded rows.  Idempotent: a second call finds
    nothing left to confirm.  Waiting means an unconfirmed registration whose
    confirmation token is still within its TTL, or a usable new-visitor
    sign-up; an older, abandoned registration stays as it is.
    """

    from courses.models.cohort import CourseRegistration
    from courses.models.pending_registration import PendingCourseRegistration
    from courses.registration_confirmation import (
        EMAIL_CONFIRMATION_TOKEN_TTL_DAYS,
        queue_confirmed_followups,
    )
    from courses.services.learner_state import bump_learner_state
    from courses.services.member_home_cache import forget_member_home

    now = now or timezone.now()
    email = normalized(email)
    done: dict = {"registrations": [], "pendings": [], "event_seats": []}
    if not email:
        return done
    # No savepoint of its own (intake 3ce11420): a failure rolls back the
    # caller's transaction with it, which is what every caller wants -- a
    # click whose cascade failed must not commit half-confirmed.
    with transaction.atomic(savepoint=False):
        _confirm_row(email, method, now)
        waiting = CourseRegistration.objects.filter(
            email_normalized=email,
            email_confirmed=False,
            email_confirmation_sent_at__gte=now - timedelta(days=EMAIL_CONFIRMATION_TOKEN_TTL_DAYS),
        )
        if exclude_registration_id is not None:
            waiting = waiting.exclude(pk=exclude_registration_id)
        pendings = PendingCourseRegistration.objects.filter(
            email_normalized=email,
            completed_at__isnull=True,
            expires_at__gt=now,
            campaign__is_active=True,
        )
        if exclude_pending_id is not None:
            pendings = pendings.exclude(pk=exclude_pending_id)
        seats = _waiting_event_seats(email, now, exclude_seat_id)
        # Check all three queues in one round trip. Run the check after the
        # address lock so it sees rows committed while we waited for the lock.
        has_registrations, has_pendings, has_seats = (
            EmailVerification.objects.filter(email_normalized=email)
            .values_list(Exists(waiting), Exists(pendings), Exists(seats))
            .get()
        )
        if has_registrations:
            for registration in waiting.select_related("campaign"):
                updated = CourseRegistration.objects.filter(
                    pk=registration.pk, email_confirmed=False
                ).update(email_confirmed=True, email_confirmation_confirmed_at=now)
                if not updated:
                    continue
                registration.email_confirmed = True
                registration.email_confirmation_confirmed_at = now
                # No post_save on a queryset UPDATE.
                forget_member_home(registration.user_id)
                bump_learner_state(
                    user_ids=[registration.user_id],
                    emails=[registration.email_normalized],
                )
                queue_confirmed_followups(registration)
                done["registrations"].append(registration.pk)
        if has_pendings:
            from courses.services.registration_flow import complete_pending_registration

            for pending in pendings.order_by("pk"):
                complete_pending_registration(pending, now=now, cascade=False)
                done["pendings"].append(pending.pk)
        if has_seats:
            done["event_seats"] = [
                str(seat.pk)
                for seat in seats.select_for_update(of=("self",))
                .select_related("event__operator_config", "user")
                .order_by("pk")
                if confirm_event_seat(seat, now)
            ]
    if done["event_seats"]:
        logger.info(
            "email_verification_event_cascade",
            extra={"event_registration_ids": done["event_seats"], "method": method},
        )
    if done["registrations"] or done["pendings"]:
        from core.ttl_cache import invalidate_ttl_caches_for_model

        invalidate_ttl_caches_for_model(CourseRegistration)
        logger.info(
            "email_verification_cascade",
            extra={
                "registration_ids": done["registrations"],
                "pending_ids": done["pendings"],
                "method": method,
            },
        )
    return done


def _confirm_row(email: str, method: str, now) -> None:
    """Lock the address's row and mark it confirmed, in one statement.

    ``INSERT ... ON CONFLICT DO UPDATE`` (in the style of ``claim``) instead of
    a savepoint, the insert-or-nothing, the locked read, the ``UPDATE`` and
    the release (intake 3ce11420).  The upsert takes the same row lock, so the
    address-first lock order holds; a confirmed row keeps its first
    confirmation's time and method.
    """

    from django.db import connection

    ops = connection.ops
    table = ops.quote_name(EmailVerification._meta.db_table)
    stamped = ops.adapt_datetimefield_value(now)
    upsert = (
        f"INSERT INTO {table} "
        "(email_normalized, requested_at, confirmed_at, confirmed_by, created_at, updated_at) "
        "VALUES (%s, NULL, %s, %s, %s, %s) "
        "ON CONFLICT (email_normalized) DO UPDATE SET "
        f"confirmed_at = COALESCE({table}.confirmed_at, excluded.confirmed_at), "
        f"confirmed_by = CASE WHEN {table}.confirmed_at IS NULL THEN excluded.confirmed_by "
        f"ELSE {table}.confirmed_by END, "
        f"updated_at = CASE WHEN {table}.confirmed_at IS NULL THEN excluded.updated_at "
        f"ELSE {table}.updated_at END"
    )
    with connection.cursor() as cursor:
        cursor.execute(upsert, [email, stamped, method, stamped, stamped])


def _waiting_event_seats(email: str, now, exclude_seat_id=None):
    """The address's pending event seats with a usable confirmation link."""

    from community_base.events.models import EventRegistration

    waiting = EventRegistration.objects.filter(
        normalized_email=email,
        status=EventRegistration.Status.PENDING_VERIFICATION,
        verification_expires_at__gt=now,
    )
    if exclude_seat_id is not None:
        waiting = waiting.exclude(pk=exclude_seat_id)
    return waiting


def confirm_event_seat(seat, now=None) -> bool:
    """Confirm one locked pending event seat; return whether it was confirmed.

    The seat's follow-ups -- the "you're registered" email and, with the box
    ticked, the newsletter consent -- go out from one durable job only now.
    A member's ticked box also activates the account's subscription when the
    account has no newsletter state of its own yet (the course confirm
    click's rule, ``confirm_registration_newsletter``): an earlier decision,
    subscribed or not, is never changed here.
    """

    from community_base.events.models import EventRegistration

    from event_registrants.registrant_mail import queue_registration_confirmed
    from events.registration_rules import may_register

    now = now or timezone.now()
    if seat.status != EventRegistration.Status.PENDING_VERIFICATION:
        return False
    if not may_register(seat.user, seat.event):
        return False
    seat.status = EventRegistration.Status.CONFIRMED
    seat.verified_at = now
    seat.verification_expires_at = None
    seat.save(update_fields=["status", "verified_at", "verification_expires_at", "updated_at"])
    if seat.user_id is not None and seat.newsletter_consent is True:
        activate_member_newsletter(seat.user, now)
    queue_registration_confirmed(seat)
    return True


def activate_member_newsletter(user, now) -> None:
    from accounts.services.newsletter_consent import (
        STATE_OFF,
        newsletter_state,
        record_confirmed_consent,
    )

    if newsletter_state(user) != STATE_OFF or user.newsletter_preference_changed_at is not None:
        return
    record_confirmed_consent(user, source="event registration", now=now)


def on_account_email_confirmed(sender, request=None, email_address=None, **kwargs) -> None:
    """allauth's own confirmation link is one of our links: the address is proven.

    The account side stays allauth's (this never verifies, links or signs in
    an account); the course side stops asking and confirms what waits on it.
    A failure here never breaks the account confirmation itself.
    """

    del sender, request, kwargs
    email = normalized(getattr(email_address, "email", "") or "")
    if not email:
        return
    try:
        # Its own savepoint: a failure here leaves the caller's transaction usable.
        with transaction.atomic():
            confirm_address(email, method=EmailVerification.Method.ACCOUNT_LINK)
    except Exception:
        logger.exception("email_verification_account_link_failed")
