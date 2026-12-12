"""DataTalks.Club policy and seat metadata for standing series registration."""

from __future__ import annotations

from typing import Any

from community_base.events.models import Event, EventRegistration, EventSeries, SeriesRegistration
from community_base.events.registration import (
    SERIES_ENROLLMENT_REGISTRATION,
    is_series_seat,
    seat_member,
)
from community_base.kernel.access import can_access
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from event_registrants.models import EventRegistrationMeta
from event_registrants.signup_events import ACTIVE_SEAT_STATUSES
from events.lifecycle import PUBLISHED_STATUSES, is_published
from events.registration_rules import is_gated
from onboarding.services import member_email_verified


def series_signup_available(series: EventSeries) -> bool:
    return series.is_active and (
        not series.is_hidden or series.events.filter(status__in=PUBLISHED_STATUSES).exists()
    )


def viewer_series_status(
    series: EventSeries, user: Any, event_ids: list[int]
) -> tuple[bool, set[int], set[int], set[int]]:
    """Standing, registered, skipped, and cancellable session IDs for this member."""

    if not user.is_authenticated:
        return False, set(), set(), set()
    standing = SeriesRegistration.objects.filter(series=series, user=user).exists()
    confirmed: set[int] = set()
    skippable: set[int] = set()
    skipped: set[int] = set()
    email = (user.email or "").strip().lower()
    seats = (
        EventRegistration.objects.filter(event__event_series=series, event__public_id__in=event_ids)
        .filter(Q(user=user) | Q(normalized_email=email))
        .select_related("event")
    )
    for seat in seats:
        public_id = seat.event.public_id
        if seat.status == EventRegistration.Status.CONFIRMED:
            confirmed.add(public_id)
            if standing and seat.user_id == user.pk and is_series_seat(seat):
                skippable.add(public_id)
        elif (
            standing and seat.status == EventRegistration.Status.CANCELLED and is_series_seat(seat)
        ):
            skipped.add(public_id)
    return standing, confirmed, skipped, skippable


def may_enroll_series_member(user: Any, event: Event, *, taken: int | None = None) -> bool:
    """Apply the site's gates before granting an automatic seat.

    ``taken`` is the precomputed count of active seats on ``event``; the
    series batch passes it so a capped event costs no extra query, while the
    package's per-session fan-out (and every other caller) keeps the default
    single count.
    """

    # Referral seats are only available through the event's own registration.
    if not is_published(event) or event.start_datetime <= timezone.now() or is_gated(event):
        return False
    if (
        not user.is_active
        or not member_email_verified(user)
        or not event.event_series.is_active
        or not can_access(user, event.event_series)
    ):
        return False
    if not event.max_participants:
        return True
    if taken is None:
        taken = EventRegistration.objects.filter(
            event=event, status__in=ACTIVE_SEAT_STATUSES
        ).count()
    return taken < event.max_participants


@transaction.atomic
def seat_series_member(
    event: Event, user: Any, *, enrollment: str = SERIES_ENROLLMENT_REGISTRATION
) -> tuple[EventRegistration | None, bool]:
    """Take a confirmed, ordinary seat and preserve the site-owned metadata."""

    # The package calls the site gate with the event row locked before
    # seating, so the capacity decision and seat creation share that lock.
    registration, created = seat_member(event, user, enrollment=enrollment)
    if created:
        EventRegistrationMeta.objects.create(registration=registration)
    return registration, created
