"""Taking a seat at an event: the one service every registration path calls.

The event page's form (``content.public_views.event_register``) and the
onboarding engine's ``event`` handler (issue #670) both seat a person here,
after the caller has applied the event's own gates (open for registration,
``events.registration_rules``).  The first-touch rule is the course
registration's (``courses.services.email_verification``, intake 223bd9d8):
the address decides.  A confirmed address takes a confirmed seat at once and
gets the "you're registered" email; any other address holds a pending seat
whose only email is the confirmation link.

The seat is one row per ``(event, normalized email)``: a cancelled or expired
row is reactivated with a new version, a pending one is refreshed, a confirmed
one is left as it is.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from events.lifecycle import (
    IN_PROGRESS,
    PUBLISHED_STATUS,
    PUBLISHED_STATUSES,
    UPCOMING,
    is_published,
    status_q,
)

if TYPE_CHECKING:
    from community_base.events.models import Event, EventSeries

#: How long the link in an email registration's confirmation message works.
EVENT_VERIFICATION_TTL = timedelta(hours=24)
#: Confirmation emails one pending registration may trigger (form submits and
#: "Resend email" together), so the form cannot be used to flood an inbox.
EVENT_VERIFICATION_MAX_SENDS = 5
#: The seat's newsletter consent source.
NEWSLETTER_SOURCE = "event-registration"


@dataclass(frozen=True)
class Seat:
    registration: Any
    created: bool
    #: The seat was already confirmed before this call (nothing was sent).
    confirmed_before: bool

    @property
    def confirmed(self) -> bool:
        from community_base.events.models import EventRegistration

        return self.registration.status == EventRegistration.Status.CONFIRMED

    @property
    def confirmed_now(self) -> bool:
        return self.confirmed and not self.confirmed_before


def send_seat_verification(
    registration, identity, canonical: str, *, already_counted: bool = False
) -> bool:
    """Queue the "confirm your registration" email; False once the cap is hit."""

    from community_base.events.tokens import generate_registration_token

    from course_management.package_mail import mail_idempotency_key, send_package_mail
    from event_registrants.sender import mail_sender_kwargs

    if already_counted:
        send_number = int((registration.abuse_metadata or {}).get("verification_sends", 1))
    else:
        sends = int((registration.abuse_metadata or {}).get("verification_sends", 0))
        if sends >= EVENT_VERIFICATION_MAX_SENDS:
            return False
        send_number = sends + 1
        registration.abuse_metadata = {
            **(registration.abuse_metadata or {}),
            "verification_sends": send_number,
        }
        registration.save(update_fields=["abuse_metadata", "updated_at"])
    site = str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")
    token = generate_registration_token(
        registration,
        action="verify",
        expiry_hours=int(EVENT_VERIFICATION_TTL.total_seconds() // 3600),
    )
    send_package_mail(
        purpose="event-registration-verify",
        to=registration.normalized_email,
        context={
            "event_title": identity.title,
            "event_url": f"{site}{canonical}",
            "verify_url": f"{site}/events/registration/verify?{urlencode({'token': token})}",
        },
        idempotency_key=mail_idempotency_key(
            "event-registration-verify",
            str(registration.pk),
            str(registration.version),
            str(send_number),
        ),
        category="events",
        user=registration.user,
        **mail_sender_kwargs(identity),
    )
    return True


def register_seat(
    identity,
    *,
    account,
    email: str,
    display_name: str,
    newsletter_consent: bool,
    company: str = "",
    sponsor_consent: bool | None = None,
    member_newsletter_opt_in: bool = True,
    now=None,
) -> Seat:
    """Seat ``account`` at ``identity`` under ``email`` (its own address).

    Every seat taken here belongs to an account: a visitor gets one through
    the onboarding engine before the seat is taken (issue #670).
    ``newsletter_consent`` is the event form's ticked box.
    ``member_newsletter_opt_in`` lets a confirmed member's tick start the
    account's own newsletter opt-in (the event page's one-click form); the
    onboarding engine applies the account consent itself and passes ``False``.
    """

    from community_base.events.models import EventRegistration
    from community_base.events.registration import clear_series_seat_source

    from accounts.services.newsletter_consent import record_signup_email_choice
    from courses.services import email_verification
    from event_registrants.models import EventOperatorConfig, EventRegistrationMeta
    from event_registrants.newsletter_contacts import queue_event_newsletter_consent
    from event_registrants.registrant_mail import send_registration_confirmed
    from events.identity import canonical_detail_path

    now = now or timezone.now()
    normalized_email = email.strip().lower()
    display_name = display_name.strip()[:200]
    canonical = canonical_detail_path(identity)
    try:
        config: EventOperatorConfig | None = identity.operator_config
    except EventOperatorConfig.DoesNotExist:
        config = None
    Status = EventRegistration.Status
    consent_required = newsletter_consent
    with transaction.atomic():
        _address, decision = email_verification.claim(normalized_email, now)
        address_confirmed = decision == email_verification.CONFIRMED
        if not address_confirmed and decision == email_verification.AWAITING:
            # The seat's own link goes out: stamp it as the latest request.
            email_verification.note_requested(_address, now)
        consent: bool | None = True if consent_required else None
        consent_version = settings.EVENT_NEWSLETTER_CONSENT_VERSION if consent_required else ""
        initial_status = Status.CONFIRMED if address_confirmed else Status.PENDING_VERIFICATION
        verified_at = now if address_confirmed else None
        expires_at = None if address_confirmed else now + EVENT_VERIFICATION_TTL
        registration, created = EventRegistration.objects.select_for_update().get_or_create(
            event=identity,
            normalized_email=normalized_email,
            defaults={
                "user": account,
                "original_email": email.strip(),
                "display_name": display_name,
                "status": initial_status,
                "verified_at": verified_at,
                "verification_expires_at": expires_at,
                "newsletter_consent": consent,
                "newsletter_consent_version": consent_version,
                "newsletter_consent_source": NEWSLETTER_SOURCE if consent else "",
                "newsletter_consented_at": now if consent else None,
                "abuse_metadata": {} if address_confirmed else {"verification_sends": 1},
            },
        )
        registration.event = identity
        confirmed_before = not created and registration.status == Status.CONFIRMED
        if not created and registration.status in {Status.CANCELLED, Status.EXPIRED}:
            clear_series_seat_source(registration)
            registration.version += 1
            registration.status = initial_status
            registration.original_email = email.strip()
            registration.display_name = display_name
            registration.cancelled_at = None
            registration.verified_at = verified_at
            registration.verification_expires_at = expires_at
            registration.newsletter_consent = consent
            registration.newsletter_consent_version = consent_version
            registration.newsletter_consent_source = NEWSLETTER_SOURCE if consent else ""
            registration.newsletter_consented_at = now if consent else None
            registration.save()
        elif not created and registration.status == Status.PENDING_VERIFICATION:
            if address_confirmed:
                registration.status = Status.CONFIRMED
                registration.verified_at = now
                registration.verification_expires_at = None
            else:
                registration.display_name = display_name or registration.display_name
                registration.verification_expires_at = expires_at
            registration.save()
        if not created and consent and not registration.newsletter_consent:
            registration.newsletter_consent = True
            registration.newsletter_consent_version = consent_version
            registration.newsletter_consent_source = NEWSLETTER_SOURCE
            registration.newsletter_consented_at = now
            registration.save()
        if registration.user_id is None:
            registration.user = account
            registration.save(update_fields=["user", "updated_at"])

        collect_company = config is not None and config.collect_company
        sharing = (
            sponsor_consent if (config is not None and config.sponsor_sharing_enabled) else None
        )
        meta_defaults = {
            "company": company.strip()[:200] if collect_company else "",
            "sponsor_sharing_consent": sharing,
            "sponsor_sharing_consented_at": now if sharing is not None else None,
        }
        if created:
            EventRegistrationMeta.objects.create(registration=registration, **meta_defaults)
        else:
            EventRegistrationMeta.objects.update_or_create(
                registration=registration,
                defaults=meta_defaults,
            )
        if registration.status == Status.PENDING_VERIFICATION:
            # The only email before the click: the confirmation link.
            send_seat_verification(registration, identity, canonical, already_counted=created)
        elif confirmed_before is not True and registration.status == Status.CONFIRMED:
            if consent_required and member_newsletter_opt_in:
                # An already confirmed member continues as before (owner rule
                # 2026-12-06): a ticked box is an opt-in our confirmation
                # click must confirm -- the account gets the newsletter-confirm
                # email (an email + password account already clicked its
                # verification link and is active at once).
                record_signup_email_choice(account, subscribe=True, source="event registration")
            send_registration_confirmed(registration)
        # A confirmed seat with the box ticked is newsletter consent; Relay is
        # told after commit (once per registration version).
        queue_event_newsletter_consent(registration)
    return Seat(registration, created, confirmed_before)


def normalize_future_published_event(event: Event, *, now: datetime) -> None:
    """Canonicalize one locked legacy occurrence without republishing it."""

    if event.status == PUBLISHED_STATUS or not is_published(event) or event.start_datetime <= now:
        return
    from community_base.events.models import Event

    from events.publication import completeness_gaps

    if completeness_gaps(event):
        return
    # A value-only update leaves publication hooks on the actual publish or attach.
    updated = Event.objects.filter(
        pk=event.pk, status=event.status, start_datetime__gt=timezone.now()
    ).update(status=PUBLISHED_STATUS)
    if updated:
        event.status = PUBLISHED_STATUS


@transaction.atomic
def register_for_event_series(series: EventSeries, user: Any) -> None:
    """Subscribe through the package, recognizing DTC's legacy publication value."""

    from community_base.events.models import EventSeries
    from community_base.events.registration import register_for_series

    series = EventSeries.objects.select_for_update(of=("self",), no_key=True).get(pk=series.pk)
    now = timezone.now()
    legacy = series.events.filter(status__in=PUBLISHED_STATUSES, start_datetime__gt=now).exclude(
        status=PUBLISHED_STATUS
    )
    if legacy.exists():
        # Take occurrence locks in the same chronological order as the package
        # and course signup, before either legacy or ordinary seats can change.
        active = (
            series.events.select_for_update(of=("self",))
            .filter(status_q(UPCOMING, now) | status_q(IN_PROGRESS, now))
            .order_by("start_datetime", "pk")
        )
        for event in active:
            normalize_future_published_event(event, now=now)
    register_for_series(series, user)


@transaction.atomic
def attach_series_session(event: Event, series: EventSeries, *, position: int | None) -> Event:
    """Attach through the package after canonicalizing a newly linked legacy session."""

    from community_base.events.models import Event, EventSeries
    from community_base.events.services import attach_event_to_series

    from event_qna.series_rooms import ensure_series_room

    series = EventSeries.objects.select_for_update(of=("self",), no_key=True).get(pk=series.pk)
    event = Event.objects.select_for_update(of=("self",)).get(pk=event.pk)
    if event.event_series_id != series.pk:
        normalize_future_published_event(event, now=timezone.now())
    elif position is None or event.series_position == position:
        # A rolling old replica can create a series without its native room.
        # The shared attach service short-circuits an existing attachment.
        ensure_series_room(series.pk)
    return attach_event_to_series(event, series, position=position)


@transaction.atomic
def skip_series_session(series: EventSeries, user: Any, public_id: int) -> bool:
    """Cancel this series seat and record the per-session opt-out together."""

    from community_base.events.models import EventRegistration, EventSeries, SeriesRegistration
    from community_base.events.registration import is_series_seat, unregister_from_event

    series = EventSeries.objects.select_for_update(of=("self",), no_key=True).get(pk=series.pk)
    if not SeriesRegistration.objects.filter(series=series, user=user).exists():
        return False
    now = timezone.now()
    event = (
        series.events.select_for_update(of=("self",))
        .filter(status_q(UPCOMING, now), public_id=public_id, start_datetime__gt=now)
        .first()
    )
    if event is None:
        return False
    seat = EventRegistration.objects.filter(
        event=event, user=user, status=EventRegistration.Status.CONFIRMED
    ).first()
    if seat is None or not is_series_seat(seat):
        return False
    _, changed = unregister_from_event(event, user)
    return changed
