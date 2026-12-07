"""The course registration flow's business steps (owner decision 2026-12-06).

Three entrances, one outcome -- a ``CourseRegistration`` linked to a verified
account:

* a **member** registers from the course page (``save_member_registration``);
* a **new visitor** fills one form (email, profile, newsletter agreement and,
  for an application course, its questions); the answers wait in a
  ``PendingCourseRegistration`` (``start_pending_registration``) and the
  emailed link completes everything (``complete_pending_registration``) --
  on any device, because the link carries the pending row's opaque token;
* the confirm page asks for one explicit click, so a mail scanner that
  follows the link registers nobody.

Side effects kept from the old flow: the ``registration.submitted`` event, the
Relay newsletter push (``queue_registration_contacts``), the confirmation email
for an unverified account address, and -- new -- one "you're registered" email
when a registration is confirmed at once.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from dataclasses import dataclass
from datetime import timedelta
from functools import partial

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from core.countries import region_for_country
from course_management.observability import record_event
from courses.models.cohort import CourseRegistration, RegistrationCampaign
from courses.models.pending_registration import PendingCourseRegistration
from courses.registration_questions import REGISTRATION_QUESTION_KEYS
from courses.services.registration_contacts import queue_registration_contacts

logger = logging.getLogger(__name__)

PENDING_TTL = timedelta(days=7)
PENDING_MAX_SENDS = 5
PENDING_RESEND_COOLDOWN = timedelta(seconds=60)
PENDING_PURPOSE = "course-registration-pending"
REGISTERED_PURPOSE = "course-registered"
RECOVERED_PURPOSE = "course-registration-recovered"
COURSE_REGISTRATION_SOURCE = "course registration"

#: The answers a new visitor's form submits that a pending row keeps.
PROFILE_PAYLOAD_KEYS = ("name", "country", "role", "company_name", "ukraine_region")
PAYLOAD_KEYS = (*PROFILE_PAYLOAD_KEYS, *REGISTRATION_QUESTION_KEYS, "accepted_newsletter")


def campaign_requires_approval(campaign) -> bool:
    """Application-style campaign: registrations wait for operator review."""

    return bool(campaign is not None and getattr(campaign, "requires_approval", False))


def _token_hash(token: str) -> str:
    return hashlib.sha256((token or "").encode()).hexdigest()


def normalized(email: str) -> str:
    return (email or "").strip().lower()


def existing_registration(campaign, *, user=None, email: str = "") -> CourseRegistration | None:
    identity = Q(pk__in=[])
    if user is not None and getattr(user, "is_authenticated", False):
        identity |= Q(user=user)
        email = email or user.email or ""
    if normalized(email):
        identity |= Q(email_normalized=normalized(email))
    return (
        CourseRegistration.objects.filter(campaign=campaign)
        .filter(identity)
        .select_related("campaign", "course")
        .first()
    )


# -- side effects -----------------------------------------------------------


def record_submitted(registration, request=None, user=None) -> None:
    record_event(
        "registration.submitted",
        request=request,
        user=user,
        properties={
            "campaign_slug": registration.campaign.slug,
            "course_slug": registration.course.slug if registration.course_id else "",
            "registration_id": registration.id,
            "accepted_newsletter": registration.accepted_newsletter,
            "requires_approval": campaign_requires_approval(registration.campaign),
            "registration_status": registration.status,
        },
    )


def _send_registration_status_mail(
    registration,
    *,
    purpose: str,
    to_email: str = "",
    idempotency_key: str = "",
) -> None:
    from course_management.mail_payloads import (
        registration_confirmation_course_context,
        registration_confirmation_urls,
        registration_email,
    )
    from course_management.package_mail import mail_idempotency_key, send_package_mail

    email = to_email or registration_email(registration)
    if not email:
        return
    campaign = registration.campaign
    course = registration.course or campaign.current_course
    urls = registration_confirmation_urls(campaign, course, token="")
    course_context = registration_confirmation_course_context(course)
    send_package_mail(
        purpose=purpose,
        to=email,
        context={
            "course_title": course_context["course_title"] or campaign.title,
            "course_url": urls["course_url"] or urls["registration_url"],
            "start_date": course_context["course_start_date"],
            "requires_approval": campaign_requires_approval(campaign),
        },
        idempotency_key=idempotency_key or mail_idempotency_key(purpose, str(registration.pk)),
        category="email_course_updates",
        user=None if to_email else registration.user,
    )


def send_registered_mail(registration) -> None:
    """The "you're registered" (or "application received") email.

    Sent once per registration that is confirmed when it is created: a
    member whose account address is verified, or a new visitor whose link
    just proved the address.  Unverified members still get the
    double-opt-in confirmation email instead.
    """

    _send_registration_status_mail(registration, purpose=REGISTERED_PURPOSE)


def send_recovered_mail(
    registration,
    *,
    to_email: str = "",
    idempotency_key: str = "",
) -> None:
    """Apology/confirmation email for a registration completed server-side."""

    _send_registration_status_mail(
        registration,
        purpose=RECOVERED_PURPOSE,
        to_email=to_email,
        idempotency_key=idempotency_key,
    )


def after_registration_created(registration, *, confirmed: bool) -> None:
    """Queue the mail and the Relay push for a new registration (on commit)."""

    from course_management.package_mail import send_registration_confirmation_mail
    from courses.registration_confirmation import (
        issue_confirmation_token,
        mark_registration_confirmed,
    )

    if confirmed:
        mark_registration_confirmed(registration)
        transaction.on_commit(partial(send_registered_mail, registration))
    else:
        issue_confirmation_token(registration)
        transaction.on_commit(partial(send_registration_confirmation_mail, registration))
    transaction.on_commit(partial(queue_registration_contacts, registration.pk))


# -- members ----------------------------------------------------------------


def save_member_registration(form, request=None):
    """Save a signed-in member's valid form; return ``(registration, created)``.

    A repeat submit (double click, back button) finds the registration the
    first one made and returns it, never an error.
    """

    from accounts.services.email_verification import is_account_email_verified

    user = form.user
    previous = existing_registration(form.campaign, user=user)
    if previous is not None:
        return previous, False
    try:
        with transaction.atomic():
            registration = form.save()
            confirmed = is_account_email_verified(user, registration.email_normalized)
            after_registration_created(registration, confirmed=confirmed)
            if registration.accepted_newsletter and confirmed:
                # An unverified address confirms the box with the
                # registration's own link (``confirm_registration_newsletter``).
                _member_newsletter_opt_in(user)
    except IntegrityError:
        return existing_registration(form.campaign, user=user), False
    record_submitted(registration, request=request, user=user)
    return registration, True


def save_registration_form(form):
    """Save a valid registration form; ``None`` when it is invalid or a duplicate.

    A duplicate that races past the form's own check loses on the unique
    (campaign, email) constraint: that becomes the form's "already
    registered" error, not a 500 (CMP bfe9924).  Unrelated integrity errors
    still raise.
    """

    from accounts.services.email_verification import is_account_email_verified

    if not form.is_valid():
        return None
    try:
        with transaction.atomic():
            registration = form.save()
    except IntegrityError:
        email = normalized(form.cleaned_data.get("email", ""))
        if not CourseRegistration.objects.filter(
            campaign=form.campaign, email_normalized=email
        ).exists():
            raise
        form.add_error("email", "You have already registered for this course.")
        return None
    user = getattr(form, "user", None)
    confirmed = bool(
        user is not None
        and getattr(user, "is_authenticated", False)
        and is_account_email_verified(user, registration.email_normalized)
    )
    after_registration_created(registration, confirmed=confirmed)
    return registration


def _member_newsletter_opt_in(user) -> None:
    """A member's ticked box: an opt-in our confirmation click must confirm.

    Owner rule 2026-12-06: even a provider-verified address gets the
    ``newsletter-confirm`` email; an email + password account already clicked
    its verification link and is active at once (the 2026-11-26 rule).
    """

    from accounts.services.newsletter_consent import record_signup_email_choice

    record_signup_email_choice(user, subscribe=True, source=COURSE_REGISTRATION_SOURCE)


def confirm_registration_newsletter(registration, now=None) -> bool:
    """The registration confirm click also confirms its ticked newsletter box.

    Only for an account that still has no newsletter state of its own (not
    subscribed, not pending, never changed it): the click is our own
    confirmation, so the subscription is active at once.
    """

    from accounts.services.newsletter_consent import (
        STATE_OFF,
        newsletter_state,
        record_confirmed_consent,
    )

    user = registration.user
    if user is None or not registration.accepted_newsletter:
        return False
    if newsletter_state(user) != STATE_OFF or user.newsletter_preference_changed_at is not None:
        return False
    record_confirmed_consent(user, source=COURSE_REGISTRATION_SOURCE, now=now)
    return True


# -- new visitors -----------------------------------------------------------


def _pending_payload(cleaned_data: dict) -> dict:
    payload = {}
    for key in PAYLOAD_KEYS:
        if key in cleaned_data:
            value = cleaned_data[key]
            payload[key] = value if isinstance(value, bool) else str(value or "")
    return payload


def _confirm_url(token: str) -> str:
    site = str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")
    return f"{site}{reverse('registration_pending_confirm', args=[token])}"


def _send_pending_mail(pending: PendingCourseRegistration, token: str) -> None:
    from course_management.mail_payloads import registration_confirmation_course_context
    from course_management.package_mail import mail_idempotency_key, send_package_mail

    campaign = pending.campaign
    course_context = registration_confirmation_course_context(campaign.current_course)
    send_package_mail(
        purpose=PENDING_PURPOSE,
        to=pending.email_normalized,
        context={
            "course_title": course_context["course_title"] or campaign.title,
            "confirm_url": _confirm_url(token),
            "start_date": course_context["course_start_date"],
            "requires_approval": campaign_requires_approval(campaign),
        },
        idempotency_key=mail_idempotency_key(
            "course-registration-pending", str(pending.pk), _token_hash(token)[:24]
        ),
        category="account",
    )


def _issue_pending_token(pending: PendingCourseRegistration, now) -> str:
    token = secrets.token_urlsafe(32)
    pending.token_hash = _token_hash(token)
    pending.expires_at = now + PENDING_TTL
    pending.send_count = (pending.send_count or 0) + 1
    pending.last_sent_at = now
    return token


def start_pending_registration(campaign, email: str, cleaned_data: dict, now=None):
    """Keep a new visitor's answers and email the confirm link.

    A second submit for the same course and address replaces the answers and
    sends a fresh link (the old one stops working), within the send cap.
    """

    now = now or timezone.now()
    email_normalized = normalized(email)
    payload = _pending_payload(cleaned_data)
    with transaction.atomic():
        # Expired answers are personal data nobody can use any more.
        PendingCourseRegistration.objects.filter(
            completed_at__isnull=True, expires_at__lt=now
        ).delete()
        pending = (
            PendingCourseRegistration.objects.select_for_update()
            .filter(
                campaign=campaign,
                email_normalized=email_normalized,
                completed_at__isnull=True,
                expires_at__gt=now,
            )
            .first()
        )
        if pending is None:
            pending = PendingCourseRegistration(
                campaign=campaign, email=email.strip(), email_normalized=email_normalized
            )
        elif pending.send_count >= PENDING_MAX_SENDS:
            pending.payload = payload
            pending.save(update_fields=["payload"])
            return pending
        pending.payload = payload
        token = _issue_pending_token(pending, now)
        pending.save()
        transaction.on_commit(partial(_send_pending_mail, pending, token))
    return pending


def resend_pending_registration(pending: PendingCourseRegistration, now=None) -> str:
    """Send a fresh link; return ``sent``, ``cooldown``, ``limit`` or ``done``."""

    now = now or timezone.now()
    with transaction.atomic():
        pending = PendingCourseRegistration.objects.select_for_update().get(pk=pending.pk)
        if pending.completed_at is not None:
            return "done"
        if pending.send_count >= PENDING_MAX_SENDS:
            return "limit"
        if pending.last_sent_at and now - pending.last_sent_at < PENDING_RESEND_COOLDOWN:
            return "cooldown"
        token = _issue_pending_token(pending, now)
        pending.save()
        transaction.on_commit(partial(_send_pending_mail, pending, token))
    return "sent"


def pending_for_token(token: str) -> PendingCourseRegistration | None:
    if not token:
        return None
    return (
        PendingCourseRegistration.objects.select_related("campaign", "campaign__current_course")
        .filter(token_hash=_token_hash(token))
        .first()
    )


def pending_is_usable(pending: PendingCourseRegistration | None, now=None) -> bool:
    now = now or timezone.now()
    return bool(
        pending is not None
        and pending.completed_at is None
        and pending.expires_at > now
        and pending.campaign.is_active
    )


@dataclass(frozen=True)
class Completion:
    registration: CourseRegistration
    user: object
    created_account: bool
    created_registration: bool


def _account_for_email(email: str):
    from allauth.account.models import EmailAddress
    from django.contrib.auth import get_user_model

    address = EmailAddress.objects.filter(email__iexact=email).select_related("user").first()
    if address is not None:
        return address.user
    return (
        get_user_model()
        .objects.filter(Q(email__iexact=email) | Q(identity__normalized_email=email))
        .order_by("pk")
        .first()
    )


def _unique_username(email: str) -> str:
    import re

    from django.contrib.auth import get_user_model

    base = re.sub(r"[^a-z0-9._-]", "", email.split("@", 1)[0].lower())[:120] or "member"
    candidate = base
    while get_user_model().objects.filter(username__iexact=candidate).exists():
        candidate = f"{base}-{secrets.token_hex(3)}"
    return candidate


def _create_account(email: str, name: str):
    """A verified account without a password, like the event quick account.

    Members sign in with Google, GitHub or Slack, whose verified address
    finds this account, or set a password with "Forgot password".
    """

    from allauth.account.models import EmailAddress
    from django.contrib.auth import get_user_model

    first_name, _, last_name = (name or "").strip().partition(" ")
    user = get_user_model()(
        email=email,
        username=_unique_username(email),
        first_name=first_name[:150],
        last_name=last_name.strip()[:150],
    )
    user.set_unusable_password()
    user.save()
    EmailAddress.objects.create(user=user, email=email, verified=True, primary=True)
    return user


def _apply_profile(user, payload: dict, *, overwrite: bool, now) -> None:
    from courses.models.learner_profile import ensure_learner_profile

    profile = ensure_learner_profile(user)
    values = {
        "certificate_name": (payload.get("name") or "").strip(),
        "country": payload.get("country") or "",
        "region": region_for_country(payload.get("country") or ""),
        "registration_role": payload.get("role") or "",
        "company_name": (payload.get("company_name") or "").strip(),
    }
    changed = []
    for field, value in values.items():
        if not value:
            continue
        if overwrite or not (getattr(profile, field) or "").strip():
            setattr(profile, field, value)
            changed.append(field)
    if overwrite:
        profile.profile_confirmed_at = now
        changed.append("profile_confirmed_at")
    if changed:
        profile.save(update_fields=list(dict.fromkeys(changed)))


def _apply_newsletter(user, payload: dict, now) -> bool:
    """Record a ticked box as confirmed consent; never touch a decided member.

    The confirm click proved the address, so it is the double opt-in click
    (the 2026-11-26 rule) -- the subscription is active at once.
    """

    from accounts.services.newsletter_consent import (
        has_newsletter_decision,
        record_confirmed_consent,
    )

    if payload.get("accepted_newsletter") is not True:
        return False
    if has_newsletter_decision(user):
        return False
    record_confirmed_consent(user, source=COURSE_REGISTRATION_SOURCE, now=now)
    return True


def complete_pending_registration(
    pending: PendingCourseRegistration,
    now=None,
    *,
    send_registered: bool = True,
) -> Completion:
    """Turn a confirmed pending registration into an account and a registration.

    Idempotent: a second click returns what the first one made.  An address
    that already has an account gets the registration on that account, but
    is never signed in by this link (the event quick-account rule): the
    caller signs in only a ``created_account``.
    """

    now = now or timezone.now()
    with transaction.atomic():
        pending = (
            PendingCourseRegistration.objects.select_for_update(of=("self",))
            .select_related("campaign", "campaign__current_course")
            .get(pk=pending.pk)
        )
        campaign: RegistrationCampaign = pending.campaign
        email = pending.email_normalized
        if pending.completed_at is not None and pending.registration_id:
            done = pending.registration
            assert done is not None
            return Completion(done, done.user, False, False)
        payload = dict(pending.payload or {})
        user = _account_for_email(email)
        created_account = user is None
        if created_account:
            user = _create_account(email, payload.get("name", ""))
        _apply_profile(user, payload, overwrite=created_account, now=now)
        newsletter_ticked = _apply_newsletter(user, payload, now)

        registration = existing_registration(campaign, user=user, email=email)
        created_registration = registration is None
        if created_registration:
            registration = _build_registration(campaign, user, pending, payload, newsletter_ticked)
            registration.email_confirmed = True
            registration.email_confirmation_confirmed_at = now
            registration.save()
            if send_registered:
                transaction.on_commit(partial(send_registered_mail, registration))
            transaction.on_commit(partial(queue_registration_contacts, registration.pk))
        pending.completed_at = now
        pending.registration = registration
        pending.payload = {}
        pending.save(update_fields=["completed_at", "registration", "payload"])
    assert registration is not None
    if created_registration:
        record_submitted(registration, user=user)
    return Completion(registration, user, created_account, created_registration)


def _build_registration(campaign, user, pending, payload, newsletter_ticked) -> CourseRegistration:
    from courses.models.learner_profile import learner_profile_for

    profile = learner_profile_for(user)
    name = (payload.get("name") or "").strip() or (profile.certificate_name if profile else "")
    country = payload.get("country") or (profile.country if profile else "")
    role = payload.get("role") or (profile.registration_role if profile else "")
    registration = CourseRegistration(
        campaign=campaign,
        course=campaign.current_course,
        user=user,
        email=pending.email,
        name=name or "",
        country=country or "",
        region=region_for_country(country or ""),
        role=role or "",
        company_name=(payload.get("company_name") or "").strip()
        or ((profile.company_name if profile else "") or ""),
        ukraine_region=payload.get("ukraine_region") or "",
        accepted_newsletter=newsletter_ticked or payload.get("accepted_newsletter") is True,
        status=(
            CourseRegistration.Status.PENDING
            if campaign_requires_approval(campaign)
            else CourseRegistration.Status.APPROVED
        ),
    )
    for key in REGISTRATION_QUESTION_KEYS:
        if key in payload:
            setattr(registration, key, payload[key])
    return registration
