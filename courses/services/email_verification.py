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
for a sign-up).  Lock order is always the address row first, then any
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
    """The address's row, locked for this transaction (created when missing)."""

    email = normalized(email)
    # Two statements whatever the state: the insert is a no-op for a known
    # address and waits out a concurrent first insert; the read then locks.
    EmailVerification.objects.bulk_create(
        [EmailVerification(email_normalized=email)], ignore_conflicts=True
    )
    return EmailVerification.objects.select_for_update().get(email_normalized=email)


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
    the row (the caller sends the email in the same transaction).  A first
    contact costs two statements: the insert carries the stamp, and the
    locked read shows it back unchanged.
    """

    now = now or timezone.now()
    email = normalized(email)
    EmailVerification.objects.bulk_create(
        [EmailVerification(email_normalized=email, requested_at=now)], ignore_conflicts=True
    )
    row = EmailVerification.objects.select_for_update().get(email_normalized=email)
    if row.confirmed_at is not None:
        return row, CONFIRMED
    if row.requested_at == now:
        return row, REQUEST
    if row.requested_at is not None and now - row.requested_at < REQUEST_WINDOW:
        return row, AWAITING
    note_requested(row, now)
    return row, REQUEST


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

    now = now or timezone.now()
    email = normalized(email)
    done: dict = {"registrations": [], "pendings": []}
    if not email:
        return done
    with transaction.atomic():
        row = lock_address(email)
        if row.confirmed_at is None:
            row.confirmed_at = now
            row.confirmed_by = method
            row.save(update_fields=["confirmed_at", "confirmed_by", "updated_at"])
        waiting = CourseRegistration.objects.filter(
            email_normalized=email,
            email_confirmed=False,
            email_confirmation_sent_at__gte=now - timedelta(days=EMAIL_CONFIRMATION_TOKEN_TTL_DAYS),
        )
        if exclude_registration_id is not None:
            waiting = waiting.exclude(pk=exclude_registration_id)
        for registration in waiting.select_related("campaign"):
            updated = CourseRegistration.objects.filter(
                pk=registration.pk, email_confirmed=False
            ).update(email_confirmed=True, email_confirmation_confirmed_at=now)
            if not updated:
                continue
            registration.email_confirmed = True
            registration.email_confirmation_confirmed_at = now
            queue_confirmed_followups(registration)
            done["registrations"].append(registration.pk)
        pendings = PendingCourseRegistration.objects.filter(
            email_normalized=email,
            completed_at__isnull=True,
            expires_at__gt=now,
            campaign__is_active=True,
        )
        if exclude_pending_id is not None:
            pendings = pendings.exclude(pk=exclude_pending_id)
        if pendings.exists():
            from courses.services.registration_flow import complete_pending_registration

            for pending in pendings.order_by("pk"):
                complete_pending_registration(pending, now=now, cascade=False)
                done["pendings"].append(pending.pk)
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
        confirm_address(email, method=EmailVerification.Method.ACCOUNT_LINK)
    except Exception:
        logger.exception("email_verification_account_link_failed")
