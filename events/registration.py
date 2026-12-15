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

from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, connections, router, transaction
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


def _can_precheck_email_on_replica() -> bool:
    if connections[DEFAULT_DB_ALIAS].in_atomic_block:
        return False
    from courses.models.email_verification import EmailVerification

    return router.db_for_read(EmailVerification) == "replica"


def _claim_and_stamp_email_verification(email: str, now: datetime) -> bool:
    """Lock the address on primary, stamp ``requested_at`` if unconfirmed, return confirmed."""

    from django.db import connection

    from courses.models.email_verification import EmailVerification
    from courses.services.email_verification import normalized

    email = normalized(email)
    ops = connection.ops
    table = ops.quote_name(EmailVerification._meta.db_table)
    stamped = ops.adapt_datetimefield_value(now)
    upsert = (
        f"INSERT INTO {table} "
        "(email_normalized, requested_at, confirmed_at, confirmed_by, created_at, updated_at) "
        "VALUES (%s, %s, NULL, '', %s, %s) "
        "ON CONFLICT (email_normalized) DO UPDATE SET "
        f"requested_at = CASE WHEN {table}.confirmed_at IS NULL "
        f"THEN excluded.requested_at ELSE {table}.requested_at END, "
        f"updated_at = CASE WHEN {table}.confirmed_at IS NULL "
        f"THEN excluded.updated_at ELSE {table}.updated_at END "
        "RETURNING confirmed_at"
    )
    with connection.cursor() as cursor:
        cursor.execute(upsert, [email, stamped, stamped, stamped])
        (confirmed_at,) = cursor.fetchone()
    return confirmed_at is not None


def registration_event(public_id: str, member_email: str) -> Event:
    """Load registration policy, without the detail page's Q&A and cohort joins."""
    from community_base.events.models import Event
    from django.db.models import Subquery

    from courses.models.email_verification import EmailVerification
    from events.identity import EventIdentityNotFound, parse_public_id

    events = Event.objects.select_related("operator_config").defer(
        "description", "description_html", "transcript_text", "timestamps", "materials"
    )
    if member_email and _can_precheck_email_on_replica():
        # Return the exact address, never an unscoped "verified" flag. A miss
        # on a lagging standby still goes through the locked primary claim.
        events = events.annotate(
            _confirmed_registration_email=Subquery(
                EmailVerification.objects.filter(
                    email_normalized=member_email.strip().lower(), confirmed_at__isnull=False
                ).values("email_normalized")[:1]
            )
        )
    try:
        return events.get(public_id=parse_public_id(public_id))
    except Event.DoesNotExist as exc:
        raise EventIdentityNotFound("unknown_event") from exc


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
    defer_confirmed_mail: bool = False,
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

    from accounts.services.newsletter_consent import (
        email_signup_already_confirmed,
        record_signup_email_choice,
    )
    from core.page_cache import count_mark_deferred, note_model_write
    from courses.services.registration_flow import batch_job_intents
    from event_registrants.models import EventOperatorConfig, EventRegistrationMeta
    from event_registrants.newsletter_contacts import queue_event_newsletter_consent
    from event_registrants.registrant_mail import (
        queue_registration_confirmed,
        queue_seat_verification,
        send_registration_confirmed,
    )
    from events.identity import canonical_detail_path
    from events.queries import invalidate_event_record_caches_on_commit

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
    address_confirmed = False
    if hasattr(identity, "_confirmed_registration_email"):
        address_confirmed = identity._confirmed_registration_email == normalized_email
    elif _can_precheck_email_on_replica():
        from courses.models.email_verification import EmailVerification

        # Confirmed addresses never unconfirm, so a replica hit avoids
        # taking the address upsert lock on the primary.
        address_confirmed = EmailVerification.objects.filter(
            email_normalized=normalized_email,
            confirmed_at__isnull=False,
        ).exists()
    signup_email_confirmed: bool | None = None
    if consent_required and member_newsletter_opt_in and account is not None:
        signup_email_confirmed = email_signup_already_confirmed(account)
    use_deferred_jobs = (
        defer_confirmed_mail and settings.COMMUNITY_BASE.get("JOBS_BACKEND") == "relay"
    )
    with ExitStack() as stack:
        if use_deferred_jobs:
            stack.enter_context(count_mark_deferred())
        stack.enter_context(transaction.atomic())
        if use_deferred_jobs:
            stack.enter_context(batch_job_intents())
        if not address_confirmed:
            address_confirmed = _claim_and_stamp_email_verification(normalized_email, now)
        consent: bool | None = True if consent_required else None
        consent_version = settings.EVENT_NEWSLETTER_CONSENT_VERSION if consent_required else ""
        initial_status = Status.CONFIRMED if address_confirmed else Status.PENDING_VERIFICATION
        verified_at = now if address_confirmed else None
        expires_at = None if address_confirmed else now + EVENT_VERIFICATION_TTL
        registration = EventRegistration(
            event=identity,
            normalized_email=normalized_email,
            user=account,
            original_email=email.strip(),
            display_name=display_name,
            status=initial_status,
            verified_at=verified_at,
            verification_expires_at=expires_at,
            newsletter_consent=consent,
            newsletter_consent_version=consent_version,
            newsletter_consent_source=NEWSLETTER_SOURCE if consent else "",
            newsletter_consented_at=now if consent else None,
            abuse_metadata={} if address_confirmed else {"verification_sends": 1},
            created_at=now,
            updated_at=now,
        )
        collect_company = config is not None and config.collect_company
        sharing = (
            sponsor_consent if (config is not None and config.sponsor_sharing_enabled) else None
        )
        meta_defaults: dict[str, Any] = {
            "company": company.strip()[:200] if collect_company else "",
            "sponsor_sharing_consent": sharing,
            "sponsor_sharing_consented_at": now if sharing is not None else None,
        }
        created = bool(_insert_seats_with_metadata([registration], **meta_defaults))
        if created:
            invalidate_event_record_caches_on_commit()
            if not use_deferred_jobs:
                note_model_write(EventRegistration)
        else:
            registration = EventRegistration.objects.select_for_update().get(
                event=identity,
                normalized_email=normalized_email,
            )
        registration.event = identity
        confirmed_before = not created and registration.status == Status.CONFIRMED
        changed = False
        verification_send_number: int | None = 1 if created and not address_confirmed else None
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
            changed = True
        elif not created and registration.status == Status.PENDING_VERIFICATION:
            if address_confirmed:
                registration.status = Status.CONFIRMED
                registration.verified_at = now
                registration.verification_expires_at = None
            else:
                registration.display_name = display_name or registration.display_name
                registration.verification_expires_at = expires_at
            changed = True
        if not created and consent and not registration.newsletter_consent:
            registration.newsletter_consent = True
            registration.newsletter_consent_version = consent_version
            registration.newsletter_consent_source = NEWSLETTER_SOURCE
            registration.newsletter_consented_at = now
            changed = True
        if registration.user_id is None and account is not None:
            registration.user = account
            changed = True
        if not created and use_deferred_jobs and registration.status == Status.PENDING_VERIFICATION:
            sends = int((registration.abuse_metadata or {}).get("verification_sends", 0))
            if sends < EVENT_VERIFICATION_MAX_SENDS:
                verification_send_number = sends + 1
                registration.abuse_metadata = {
                    **(registration.abuse_metadata or {}),
                    "verification_sends": verification_send_number,
                }
                changed = True
        if changed:
            registration.save()

        if not created:
            # The outer transaction still holds the row locks. Skip the
            # update_or_create savepoint and any write for unchanged answers.
            meta, meta_created = EventRegistrationMeta.objects.select_for_update().get_or_create(
                registration=registration,
                defaults=meta_defaults,
            )
            if not meta_created:
                changed_fields = [
                    name for name, value in meta_defaults.items() if getattr(meta, name) != value
                ]
                if changed_fields:
                    for name in changed_fields:
                        setattr(meta, name, meta_defaults[name])
                    meta.save(update_fields=[*changed_fields, "updated_at"])
        if registration.status == Status.PENDING_VERIFICATION:
            # The only email before the click: the confirmation link.
            if use_deferred_jobs:
                if verification_send_number is not None:
                    queue_seat_verification(registration, send_number=verification_send_number)
            else:
                send_seat_verification(registration, identity, canonical, already_counted=created)
        elif confirmed_before is not True and registration.status == Status.CONFIRMED:
            if consent_required and member_newsletter_opt_in and account is not None:
                # An already confirmed member continues as before (owner rule
                # 2026-12-06): a ticked box is an opt-in our confirmation
                # click must confirm -- the account gets the newsletter-confirm
                # email (an email + password account already clicked its
                # verification link and is active at once).  Without an account
                # (the visitor's email form) the tick stays on the seat; the
                # list signup below carries it.
                record_signup_email_choice(
                    account,
                    subscribe=True,
                    source="event registration",
                    already_confirmed=signup_email_confirmed,
                    defer_confirmation_mail=use_deferred_jobs,
                )
            if use_deferred_jobs:
                queue_registration_confirmed(registration)
            else:
                send_registration_confirmed(registration)
                queue_event_newsletter_consent(registration)
        else:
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
    """Subscribe, recognizing DTC's legacy publication value, in O(1) queries.

    Same contract as the shared package's ``register_for_series`` (the
    standing row, forgotten opt-outs on a first join, one confirmation mail,
    one seat per eligible session, a skip or cancellation left exactly as the
    member left it), but the package seats one session per call -- an event
    lock, a seat lookup, an insert, a meta insert, an opt-out delete and a
    round of cache invalidations each -- which measured ~14 statements per
    session on the test client and 50 primary statements for one series
    registration in production.  This locks the series once, reads every
    session, seat and opt-out in one query each, and writes every seat with
    two ``bulk_create`` calls, so the statement count no longer depends on
    the number of sessions.
    """

    from community_base.events.models import (
        Event,
        EventRegistration,
        EventSeries,
        SeriesOccurrenceOptOut,
        SeriesRegistration,
    )
    from community_base.events.registration import (
        SERIES_ENROLLMENT_REGISTRATION,
        SERIES_SEAT_SOURCE,
        SeriesEnrollmentSummary,
    )
    from community_base.events.signals import series_registered
    from community_base.kernel.access import can_access
    from django.db.models import Count, Q

    from event_registrants.models import EventRegistrationMeta
    from event_registrants.signup_events import ACTIVE_SEAT_STATUSES
    from events.series_registration import may_enroll_series_member
    from onboarding.services import member_email_verified

    #: ``acquisition_metadata["cancelled_by_series"]``: the series whose
    #: cancellation cancelled the seat.  Mirrors the package's private
    #: ``_SERIES_CANCELLED``; the lookup string is a literal either way, and
    #: the standing skip/rejoin tests pin the behavior.
    CANCELLED_BY_SERIES = "cancelled_by_series"

    series = EventSeries.objects.select_for_update(of=("self",), no_key=True).get(pk=series.pk)
    now = timezone.now()
    legacy = series.events.filter(status__in=PUBLISHED_STATUSES, start_datetime__gt=now).exclude(
        status=PUBLISHED_STATUS
    )
    if legacy.exists():
        # Take occurrence locks in the same chronological order as the package
        # and course signup, before either legacy or ordinary seats can change.
        # The host links ride along so the completeness check below reads no
        # further rows.
        active = (
            series.events.select_for_update(of=("self",))
            .filter(status_q(UPCOMING, now) | status_q(IN_PROGRESS, now))
            .order_by("start_datetime", "pk")
            .prefetch_related("event_host_links")
        )
        for event in active:
            normalize_future_published_event(event, now=now)
    standing, created = SeriesRegistration.objects.get_or_create(series=series, user=user)
    if created:
        SeriesOccurrenceOptOut.objects.filter(series=series, user=user).delete()
    occurrences = [
        event
        for event in series.events.select_related("event_series", "operator_config")
        .exclude(status__in=("draft", "cancelled", "archived"))
        .order_by("start_datetime", "pk")
        if is_published(event) and event.start_datetime > now
    ]
    if occurrences:
        # One lock acquisition for the whole batch, in the same
        # chronological order the package locks one session at a time, so a
        # concurrent single-session registration queues behind this batch
        # instead of racing its inserts.
        list(
            Event.objects.select_for_update(of=("self",))
            .filter(pk__in=[event.pk for event in occurrences])
            .order_by("start_datetime", "pk")
        )
    # One read for the questionnaire's member state; every gate below then
    # rides the object cached on the user instead of re-reading the address.
    member_email_verified(user)
    email = (user.email or "").strip().lower()
    if created:
        opted_out: set[int] = set()
    elif occurrences:
        opted_out = set(
            SeriesOccurrenceOptOut.objects.filter(user=user, event__in=occurrences).values_list(
                "event_id", flat=True
            )
        )
    else:
        opted_out = set()
    by_event: dict[int, Any] = {}
    if occurrences and email:
        for seat in (
            EventRegistration.objects.filter(event__in=occurrences)
            .filter(Q(user=user) | Q(normalized_email=email))
            .order_by("-created_at", "id")
        ):
            by_event.setdefault(seat.event_id, seat)
    capped = [event for event in occurrences if event.max_participants]
    taken: dict[int, int] = {}
    if capped:
        for row in (
            EventRegistration.objects.filter(
                event_id__in=[event.pk for event in capped],
                status__in=ACTIVE_SEAT_STATUSES,
            )
            .values("event_id")
            .annotate(total=Count("id"))
        ):
            taken[row["event_id"]] = row["total"]
    restorable: dict[int, Any] = {}
    if created and occurrences:
        # A first join restores what this standing's own cancellation took:
        # cancelled series seats the member never explicitly skipped.
        for seat in EventRegistration.objects.filter(
            event__in=occurrences,
            user=user,
            status=EventRegistration.Status.CANCELLED,
            acquisition_metadata__source=SERIES_SEAT_SOURCE,
            acquisition_metadata__cancelled_by_series=series.pk,
        ):
            restorable.setdefault(seat.event_id, seat)
    counts = {"registered": 0, "already_registered": 0, "no_access": 0, "opted_out": 0}
    to_restore: list[Any] = []
    to_create: list[Any] = []
    for event in occurrences:
        if event.pk in opted_out:
            counts["opted_out"] += 1
        elif (
            not email
            or not may_enroll_series_member(user, event, taken=taken.get(event.pk, 0))
            # The site gate checks the series; the seat itself still needs
            # the session, the way the package's per-session seater requires
            # it (a gated child of an open series seats nobody).
            or not can_access(user, event)
        ):
            counts["no_access"] += 1
        elif event.pk in restorable:
            counts["registered"] += 1
            to_restore.append(restorable[event.pk])
        elif event.pk in by_event:
            counts["already_registered"] += 1
        else:
            counts["registered"] += 1
            to_create.append(event)
    if to_restore:
        for seat in to_restore:
            metadata = dict(seat.acquisition_metadata or {})
            metadata.pop(CANCELLED_BY_SERIES, None)
            seat.acquisition_metadata = metadata
            seat.status = EventRegistration.Status.CONFIRMED
            seat.version += 1
            seat.cancelled_at = None
            seat.verified_at = now
            seat.verification_expires_at = None
            seat.updated_at = now
        EventRegistration.objects.bulk_update(
            to_restore,
            [
                "acquisition_metadata",
                "status",
                "version",
                "cancelled_at",
                "verified_at",
                "verification_expires_at",
                "updated_at",
            ],
        )
    new_seats: list[Any] = []
    if to_create:
        display_name = ((user.get_full_name() or "") or (user.username or ""))[:200]
        for event in to_create:
            new_seats.append(
                EventRegistration(
                    event=event,
                    user=user,
                    original_email=user.email,
                    normalized_email=email,
                    display_name=display_name,
                    status=EventRegistration.Status.CONFIRMED,
                    verified_at=now,
                    acquisition_metadata={
                        "source": SERIES_SEAT_SOURCE,
                        "series_enrollment": SERIES_ENROLLMENT_REGISTRATION,
                        "series_id": series.pk,
                    },
                )
            )
        # A concurrent single-session registration may win one (event,
        # address) row between the lookup above and this insert; the loser is
        # that member's seat either way, so conflicts are skipped and the
        # meta rows below cover exactly the seats this batch wrote.
        EventRegistration.objects.bulk_create(new_seats, ignore_conflicts=True)
        fresh = EventRegistration.objects.filter(event__in=to_create).filter(
            Q(user=user) | Q(normalized_email=email)
        )
        ours = [
            seat
            for seat in fresh
            if seat.user_id == user.pk
            and (seat.acquisition_metadata or {}).get("source") == SERIES_SEAT_SOURCE
            and (seat.acquisition_metadata or {}).get("series_id") == series.pk
        ]
        if ours:
            EventRegistrationMeta.objects.bulk_create(
                [EventRegistrationMeta(registration=seat) for seat in ours],
                ignore_conflicts=True,
            )
    else:
        ours = []
    summary = SeriesEnrollmentSummary(
        registered=counts["registered"],
        already_registered=counts["already_registered"],
        no_access=counts["no_access"],
        opted_out=counts["opted_out"],
        total_occurrences=len(occurrences),
    )
    registrations = [*to_restore, *ours]
    if created:
        transaction.on_commit(
            lambda: series_registered.send(
                sender=SeriesRegistration,
                standing=standing,
                series=series,
                user=user,
                summary=summary,
                registrations=registrations,
            )
        )
    if created or to_restore or to_create:
        # ``bulk_create``/``bulk_update`` send no ``post_save``: replicate the
        # per-row invalidations once for the whole batch.  (Per-seat
        # ``event_registered`` sends need no replica: no receiver is
        # connected.)  Meta and opt-out rows are page-cache private; their
        # TTL caches still move.
        from core.page_cache import note_model_write
        from core.ttl_cache import invalidate_ttl_caches_for_model
        from events.queries import invalidate_event_record_caches

        if created:
            note_model_write(SeriesRegistration)
            invalidate_ttl_caches_for_model(SeriesRegistration)
            invalidate_ttl_caches_for_model(SeriesOccurrenceOptOut)
        if to_restore or to_create:
            note_model_write(EventRegistration)
            invalidate_ttl_caches_for_model(EventRegistration)
            invalidate_ttl_caches_for_model(EventRegistrationMeta)
            invalidate_event_record_caches()


@dataclass(frozen=True)
class SeriesBatchSeat:
    """One site seat row the batch read saw for an event."""

    event_id: int
    id: Any
    status: str
    user_id: Any | None
    version: int
    acquisition_metadata: dict[str, Any]


@dataclass(frozen=True)
class SeriesBatchEvent:
    """One candidate session with its operator rule and the member's seats."""

    id: int
    status: str
    start_datetime: Any
    max_participants: int | None
    required_level: int | None
    registration_rule: str | None
    referral_campaign_id: int | None
    referral_cohort_id: int | None
    referral_threshold: int
    seats: tuple[SeriesBatchSeat, ...]


@dataclass(frozen=True)
class SeriesRegisterBatch:
    """Everything POST /events/series/<slug>/register reads, in one statement.

    The series row, its candidate sessions, their operator rules, the
    member's seats on them, and the questionnaire inputs (verified address,
    saved bio) come back in a single round trip, so the commit below only
    writes.  A batch whose series is missing, inactive, or hidden with no
    published session never reaches the view: the loader raises ``Http404``.
    """

    slug: str
    series_id: int
    series_name: str
    series_required_level: int | None
    series_is_hidden: bool
    now: Any
    email: str
    display_name: str
    email_verified: bool
    needs_questionnaire: bool
    events: tuple[SeriesBatchEvent, ...]


def _coerce_batch_datetime(value: Any) -> Any | None:
    """A raw batch timestamp as an aware datetime (raw cursors skip converters)."""

    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            from datetime import UTC

            return value.replace(tzinfo=UTC)
        return value
    from django.utils.dateparse import parse_datetime

    parsed = parse_datetime(str(value))
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        from datetime import UTC

        return parsed.replace(tzinfo=UTC)
    return parsed


def load_series_register_batch(slug: str, user: Any) -> SeriesRegisterBatch:
    """Read the series, sessions, seats and member flags for the register POST.

    One ``SELECT`` on the read router (the standby in production): the series
    row, every non-retired session with its operator rule, the member's seats
    on each session, and the two questionnaire inputs.  Raises ``Http404``
    with the same meaning as the detail view's lookup (unknown slug,
    inactive series, or a hidden series with no published session).
    """

    import json as _json

    from community_base.events.models import VISIBILITY_HIDDEN, EventSeries
    from django.db import connections, router
    from django.http import Http404

    now = timezone.now()
    email = (user.email or "").strip().lower()
    display_name = ((user.get_full_name() or "") or (user.username or ""))[:200]
    sql = (
        "SELECT s.id, s.slug, s.name, s.required_level, s.visibility, "
        "e.id, e.status, e.start_datetime, e.max_participants, e.required_level, "
        "oc.registration_rule, oc.referral_campaign_id, oc.referral_cohort_id, "
        "oc.referral_threshold, r.id, r.status, r.user_id, r.version, "
        "r.acquisition_metadata, "
        "EXISTS(SELECT 1 FROM account_emailaddress a WHERE a.user_id = %s "
        "AND a.verified AND UPPER(a.email) = UPPER(%s)), "
        "EXISTS(SELECT 1 FROM courses_learnerprofile p WHERE p.user_id = %s "
        "AND p.about_me IS NOT NULL AND TRIM(p.about_me) <> '') "
        "FROM events_eventseries s "
        "LEFT JOIN events_event e ON e.event_series_id = s.id "
        "AND e.status NOT IN ('draft', 'cancelled', 'archived') "
        "LEFT JOIN event_registrants_eventoperatorconfig oc ON oc.event_id = e.id "
        "LEFT JOIN events_eventregistration r ON r.event_id = e.id "
        "AND (r.user_id = %s OR r.normalized_email = %s) "
        "WHERE s.slug = %s AND s.is_active "
        "ORDER BY e.start_datetime ASC, e.id ASC, r.created_at DESC, r.id ASC"
    )
    params: list[Any] = [user.pk, user.email or "", user.pk, user.pk, email, slug]
    using = router.db_for_read(EventSeries)
    with connections[using].cursor() as cursor:
        cursor.execute(sql, params)
        rows = cursor.fetchall()
    if not rows:
        raise Http404("Event series not found.")
    first = rows[0]
    series_id = int(first[0])
    series_required_level = first[3]
    series_is_hidden = str(first[4]) == VISIBILITY_HIDDEN
    email_verified = bool(first[19])
    has_bio = bool(first[20])
    events: dict[int, dict[str, Any]] = {}
    for row in rows:
        event_id = row[5]
        if event_id is None:
            continue
        event_id = int(event_id)
        entry = events.get(event_id)
        if entry is None:
            entry = {
                "id": event_id,
                "status": str(row[6]),
                "start_datetime": row[7],
                "max_participants": row[8],
                "required_level": row[9],
                "registration_rule": row[10],
                "referral_campaign_id": row[11],
                "referral_cohort_id": row[12],
                "referral_threshold": int(row[13] or 0),
                "seats": [],
            }
            events[event_id] = entry
        if row[14] is not None:
            metadata = row[18]
            if isinstance(metadata, str):
                try:
                    metadata = _json.loads(metadata)
                except ValueError:
                    metadata = {}
            entry["seats"].append(
                SeriesBatchSeat(
                    event_id=event_id,
                    id=row[14],
                    status=str(row[15]) if row[15] is not None else "",
                    user_id=row[16],
                    version=int(row[17] or 0),
                    acquisition_metadata=dict(metadata or {}),
                )
            )
    from events.lifecycle import PUBLISHED_STATUSES

    if series_is_hidden and not any(
        str(row[6]) in PUBLISHED_STATUSES for row in rows if row[5] is not None
    ):
        raise Http404("Event series not found.")
    ordered = tuple(
        SeriesBatchEvent(
            id=entry["id"],
            status=entry["status"],
            start_datetime=entry["start_datetime"],
            max_participants=entry["max_participants"],
            required_level=entry["required_level"],
            registration_rule=entry["registration_rule"],
            referral_campaign_id=entry["referral_campaign_id"],
            referral_cohort_id=entry["referral_cohort_id"],
            referral_threshold=entry["referral_threshold"],
            seats=tuple(entry["seats"]),
        )
        for entry in events.values()
    )
    return SeriesRegisterBatch(
        slug=str(first[1]),
        series_id=series_id,
        series_name=str(first[2]),
        series_required_level=series_required_level,
        series_is_hidden=series_is_hidden,
        now=now,
        email=email,
        display_name=display_name,
        email_verified=email_verified,
        # Mirrors ``onboarding.services.member_can_reuse`` (a saved bio plus
        # a verified address skips the questionnaire); pinned by the parity
        # test in ``events.tests.test_series_register_post_budgets``.
        needs_questionnaire=not (email_verified and has_bio),
        events=ordered,
    )


def _insert_standing_once(series_id: int, user: Any, now: Any) -> tuple[Any | None, bool]:
    """Insert the standing row without a savepoint; the PK when it won."""

    from community_base.events.models import SeriesRegistration
    from django.db.models.constants import OnConflict
    from django.db.models.sql import InsertQuery

    standing = SeriesRegistration(series_id=series_id, user_id=user.pk, registered_at=now)
    query = InsertQuery(
        SeriesRegistration,
        on_conflict=OnConflict.IGNORE,
        unique_fields=[
            SeriesRegistration._meta.get_field("series"),
            SeriesRegistration._meta.get_field("user"),
        ],
    )
    # The insert compiler uses the supplied fields verbatim. Omit the
    # auto-generated primary key so PostgreSQL assigns it instead of NULL.
    fields = [field for field in SeriesRegistration._meta.concrete_fields if not field.primary_key]
    query.insert_values(fields, [standing])
    connection = connections[DEFAULT_DB_ALIAS]
    ((compiled_sql, params),) = query.get_compiler(using=DEFAULT_DB_ALIAS).as_sql()
    compiled_sql = (
        f"{compiled_sql} RETURNING {connection.ops.quote_name(SeriesRegistration._meta.pk.column)}"
    )
    with connection.cursor() as cursor:
        cursor.execute(compiled_sql, params)
        row = cursor.fetchone()
    if row is None:
        return None, False
    return row[0], True


def _insert_seats_with_metadata(
    rows: list[Any],
    *,
    company: str = "",
    sponsor_sharing_consent: bool | None = None,
    sponsor_sharing_consented_at: datetime | None = None,
) -> dict[int, Any]:
    """Insert the batch seats, skipping rows a concurrent seater won.

    One multi-row ``INSERT ... ON CONFLICT DO NOTHING RETURNING``: no
    savepoint, no pre-read, and the returned ``{event_id: seat pk}`` covers
    exactly the seats this batch wrote (a concurrent single-session
    registration that won one address row is that member's seat either way).
    """

    from community_base.events.models import EventRegistration
    from django.db.models.constants import OnConflict
    from django.db.models.sql import InsertQuery

    from event_registrants.models import EventRegistrationMeta

    if not rows:
        return {}
    query = InsertQuery(
        EventRegistration,
        on_conflict=OnConflict.IGNORE,
        unique_fields=[
            EventRegistration._meta.get_field("event"),
            EventRegistration._meta.get_field("normalized_email"),
        ],
    )
    query.insert_values(EventRegistration._meta.concrete_fields, rows)
    connection = connections[DEFAULT_DB_ALIAS]
    ((compiled_sql, params),) = query.get_compiler(using=DEFAULT_DB_ALIAS).as_sql()
    quote = connection.ops.quote_name
    meta = EventRegistration._meta
    compiled_sql = (
        f"{compiled_sql} RETURNING {quote(meta.pk.column)}, {quote(meta.get_field('event').column)}"
    )
    from onboarding.pg_writes import is_postgres

    combine_metadata = is_postgres(DEFAULT_DB_ALIAS)
    if combine_metadata:
        # Only rows actually inserted by this request feed the metadata write.
        # A concurrent winner's consent and company must never be overwritten.
        table = quote(EventRegistrationMeta._meta.db_table)
        compiled_sql = (
            f"WITH seats AS ({compiled_sql}), metadata AS ("
            f"INSERT INTO {table} (registration_id, company, sponsor_sharing_consent, "
            "sponsor_sharing_consented_at, created_at, updated_at) "
            f"SELECT {quote(meta.pk.column)}, %s, %s, %s, statement_timestamp(), "
            "statement_timestamp() FROM seats) SELECT * FROM seats"
        )
        params = (*params, company, sponsor_sharing_consent, sponsor_sharing_consented_at)
    with connection.cursor() as cursor:
        cursor.execute(compiled_sql, params)
        inserted = {int(event_id): meta.pk.to_python(pk) for pk, event_id in cursor.fetchall()}
    if inserted and not combine_metadata:
        EventRegistrationMeta.objects.bulk_create(
            [
                EventRegistrationMeta(
                    registration_id=pk,
                    company=company,
                    sponsor_sharing_consent=sponsor_sharing_consent,
                    sponsor_sharing_consented_at=sponsor_sharing_consented_at,
                )
                for pk in inserted.values()
            ]
        )
    return inserted


def invalidate_series_registration_caches_on_commit() -> None:
    """Fresh event/series reads after a series registration, in one shared write.

    ``invalidate_event_record_caches_on_commit`` already bumps the two event
    record generations in a single ``set_many``; the process-local event and
    person bundles are cleared at once (no Redis round trip).  Every other
    registered cache that depends on one of the models a series registration
    writes gets the same treatment: locals cleared now, shared generations
    bumped once on commit.  The count mark is owned by the confirmation
    worker (``events.series_mail.series_confirmation_job``), which notes the
    registration write the way the single-event followups do.
    """

    import uuid as _uuid

    from django.db import transaction

    from core.ttl_cache import (
        _SHARED_GENERATION_TIMEOUT,
        SharedTTLCache,
        TieredTTLCache,
        _registered_caches,
        _registry_lock,
    )
    from events.queries import (
        _PUBLISHED_RECORDS_STAMP_CACHE,
        _UPCOMING_RECORDS_CACHE,
        invalidate_event_record_caches_on_commit,
    )

    invalidate_event_record_caches_on_commit()
    try:
        from content.person_content import clear_person_view_local
        from content.public_views import clear_event_bundle_local

        clear_event_bundle_local()
        clear_person_view_local()
    except Exception:
        pass
    known = {
        _PUBLISHED_RECORDS_STAMP_CACHE._shared._generation_key(),
        _UPCOMING_RECORDS_CACHE._shared._generation_key(),
    }
    from community_base.events.models import (
        EventRegistration,
        SeriesOccurrenceOptOut,
        SeriesRegistration,
    )

    from event_registrants.models import EventRegistrationMeta

    senders = (
        EventRegistration,
        SeriesRegistration,
        SeriesOccurrenceOptOut,
        EventRegistrationMeta,
    )
    with _registry_lock:
        caches = tuple(_registered_caches)
    pending: set[str] = set()
    for cache in caches:
        try:
            matches = any(cache.matches_model(sender) for sender in senders)
        except Exception:
            continue
        if not matches:
            continue
        try:
            if isinstance(cache, TieredTTLCache):
                cache.clear()
                pending.add(cache._shared._generation_key())
            elif isinstance(cache, SharedTTLCache):
                pending.add(cache._generation_key())
            else:
                cache.clear()
        except Exception:
            continue
    pending -= known
    if not pending:
        return

    def _bump_rest() -> None:
        backend = SharedTTLCache._backend()
        keys = {key: _uuid.uuid4().hex for key in sorted(pending)}
        write = getattr(backend, "set_many_pickled", None)
        if callable(write):
            import pickle as _pickle

            write(
                {
                    key: (
                        _pickle.dumps(value, _pickle.HIGHEST_PROTOCOL),
                        _SHARED_GENERATION_TIMEOUT,
                    )
                    for key, value in keys.items()
                }
            )
        else:
            backend.set_many(keys, _SHARED_GENERATION_TIMEOUT)

    transaction.on_commit(_bump_rest)


@transaction.atomic
def commit_series_register_batch(batch: SeriesRegisterBatch, user: Any) -> None:
    """Seat the batch's eligible sessions in O(1) primary statements.

    The loader above already read everything on the standby, so this
    transaction only writes: the standing row (one upsert without a
    savepoint), the restored seats (only on a rejoin that cancelled its own
    series seats), the new seats with their metadata (one PostgreSQL
    statement), and the durable confirmation intent. Capped sessions
    recount under their row locks; every other gate rides the batch, which is
    seconds old at most.
    """

    from community_base.events.models import (
        Event,
        EventRegistration,
        SeriesOccurrenceOptOut,
        SeriesRegistration,
    )
    from community_base.events.registration import (
        SERIES_ENROLLMENT_REGISTRATION,
        SERIES_SEAT_SOURCE,
        SeriesEnrollmentSummary,
    )
    from community_base.events.signals import series_registered
    from community_base.kernel.access import can_access
    from django.db.models import Count

    from event_registrants.signup_events import ACTIVE_SEAT_STATUSES
    from events.lifecycle import PUBLISHED_STATUS, PUBLISHED_STATUSES

    #: ``acquisition_metadata["cancelled_by_series"]``: the series whose
    #: cancellation cancelled the seat.  Mirrors the string the package's
    #: private ``_SERIES_CANCELLED`` writes; the standing skip/rejoin tests
    #: pin the behavior.
    CANCELLED_BY_SERIES = "cancelled_by_series"

    now = batch.now
    email = batch.email
    normalized: set[int] = set()
    legacy_ids = [
        event.id
        for event in batch.events
        if event.status != PUBLISHED_STATUS
        and event.status in PUBLISHED_STATUSES
        and (_coerce_batch_datetime(event.start_datetime) or now) > now
    ]
    if legacy_ids:
        # A legacy session that has not started yet registers as its
        # published self, reusing the site's canonicalization (including its
        # completeness guard) instead of duplicating it.
        for legacy_event in (
            Event.objects.select_related("event_series", "operator_config")
            .prefetch_related("event_host_links")
            .filter(pk__in=legacy_ids)
        ):
            normalize_future_published_event(legacy_event, now=now)
            if legacy_event.status == PUBLISHED_STATUS:
                normalized.add(legacy_event.pk)

    standing_id, created = _insert_standing_once(batch.series_id, user, now)
    if created:
        # A standing is born with no opt-outs: they are only ever recorded
        # while a standing exists (the skip and single-seat cancel paths
        # both require one), and cancelling the standing deletes them with
        # it.  No delete here.
        opted_out: set[int] = set()
    else:
        opted_out = set(
            SeriesOccurrenceOptOut.objects.filter(
                series_id=batch.series_id,
                user=user,
                event_id__in=[event.id for event in batch.events],
            ).values_list("event_id", flat=True)
        )
    capped = [event for event in batch.events if event.max_participants]
    taken: dict[int, int] = {}
    if capped:
        # Only capped sessions need fresh counts, under their row locks so a
        # concurrent single-session seater queues behind this batch instead
        # of racing its inserts.  The lock query projects the primary key
        # only: the rows are discarded, so reading the sessions' wide
        # description columns back from the primary would be wire and decode
        # time for nothing (the row locks are the same either way).
        list(
            Event.objects.select_for_update(of=("self",))
            .filter(pk__in=[event.id for event in capped])
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        for row in (
            EventRegistration.objects.filter(
                event_id__in=[event.id for event in capped],
                status__in=ACTIVE_SEAT_STATUSES,
            )
            .values("event_id")
            .annotate(total=Count("id"))
        ):
            taken[row["event_id"]] = row["total"]
    series_ok = can_access(user, batch.series_required_level)

    def _enrollable(event: SeriesBatchEvent) -> bool:
        status = PUBLISHED_STATUS if event.id in normalized else event.status
        if status not in PUBLISHED_STATUSES:
            return False
        start = _coerce_batch_datetime(event.start_datetime)
        if start is None or not start > now:
            return False
        if not email or not user.is_active or not batch.email_verified:
            return False
        # A referral-gated child seats nobody from the series batch, the way
        # the site gate requires (``may_enroll_series_member``): the rule only
        # gates when its campaign, cohort and threshold are all set.
        if (
            event.registration_rule == "course_referrals"
            and event.referral_campaign_id is not None
            and event.referral_cohort_id is not None
            and event.referral_threshold
        ):
            return False
        if event.max_participants and taken.get(event.id, 0) >= event.max_participants:
            return False
        if not series_ok:
            return False
        return can_access(user, event.required_level or 0)

    counts = {"registered": 0, "already_registered": 0, "no_access": 0, "opted_out": 0}
    to_restore: list[SeriesBatchSeat] = []
    to_create_events: list[SeriesBatchEvent] = []
    for event in batch.events:
        if event.id in opted_out:
            counts["opted_out"] += 1
            continue
        restorable = next(
            (
                seat
                for seat in event.seats
                if seat.status == EventRegistration.Status.CANCELLED
                and (seat.acquisition_metadata or {}).get("source") == SERIES_SEAT_SOURCE
                and (seat.acquisition_metadata or {}).get("cancelled_by_series") == batch.series_id
            ),
            None,
        )
        if not _enrollable(event):
            counts["no_access"] += 1
        elif created and restorable is not None:
            counts["registered"] += 1
            to_restore.append(restorable)
        elif event.seats:
            counts["already_registered"] += 1
        else:
            counts["registered"] += 1
            to_create_events.append(event)
    if to_restore:
        # One UPDATE for every restored seat: the version moves on and the
        # standing's own cancellation marker is forgotten.
        restore_rows = []
        for seat in to_restore:
            metadata = dict(seat.acquisition_metadata or {})
            metadata.pop(CANCELLED_BY_SERIES, None)
            restore_rows.append(
                EventRegistration(
                    id=seat.id,
                    version=seat.version + 1,
                    status=EventRegistration.Status.CONFIRMED,
                    acquisition_metadata=metadata,
                    cancelled_at=None,
                    verified_at=now,
                    verification_expires_at=None,
                    updated_at=now,
                )
            )
        EventRegistration.objects.bulk_update(
            restore_rows,
            [
                "acquisition_metadata",
                "status",
                "version",
                "cancelled_at",
                "verified_at",
                "verification_expires_at",
                "updated_at",
            ],
        )
    new_rows: list[Any] = []
    for event in to_create_events:
        new_rows.append(
            EventRegistration(
                event_id=event.id,
                user_id=user.pk,
                original_email=user.email,
                normalized_email=email,
                display_name=batch.display_name,
                status=EventRegistration.Status.CONFIRMED,
                verified_at=now,
                verification_expires_at=None,
                created_at=now,
                updated_at=now,
                acquisition_metadata={
                    "source": SERIES_SEAT_SOURCE,
                    "series_enrollment": SERIES_ENROLLMENT_REGISTRATION,
                    "series_id": batch.series_id,
                },
            )
        )
    inserted = _insert_seats_with_metadata(new_rows)
    summary = SeriesEnrollmentSummary(
        registered=counts["registered"],
        already_registered=counts["already_registered"],
        no_access=counts["no_access"],
        opted_out=counts["opted_out"],
        total_occurrences=len(batch.events),
    )
    if created:
        from community_base.events.models import EventSeries as _Series

        standing = SeriesRegistration(
            id=standing_id,
            series_id=batch.series_id,
            user_id=user.pk,
            registered_at=now,
        )
        series = _Series(
            id=batch.series_id,
            slug=batch.slug,
            name=batch.series_name,
        )
        # The insert compiler populated the timestamps on these same objects.
        # Only send seats whose INSERT won the uniqueness race.
        registrations = [seat for seat in new_rows if inserted.get(seat.event_id) == seat.pk]
        for seat in to_restore:
            metadata = dict(seat.acquisition_metadata or {})
            metadata.pop(CANCELLED_BY_SERIES, None)
            registrations.append(
                EventRegistration(
                    id=seat.id,
                    event_id=seat.event_id,
                    user_id=user.pk,
                    original_email=user.email,
                    normalized_email=email,
                    display_name=batch.display_name,
                    status=EventRegistration.Status.CONFIRMED,
                    version=seat.version + 1,
                    verified_at=now,
                    updated_at=now,
                    acquisition_metadata=metadata,
                )
            )
        from events.series_mail import queue_series_confirmation

        # A committed standing must always have its durable outbox entry.
        # The worker is notified after commit, as are other signal receivers.
        queue_series_confirmation(standing_id=standing.pk, series_id=series.pk, user_id=user.pk)
        # The payload instances mirror the written rows for read-only
        # receivers; the confirmation worker reloads its own rows.
        transaction.on_commit(
            lambda: series_registered.send(
                sender=SeriesRegistration,
                standing=standing,
                series=series,
                user=user,
                summary=summary,
                registrations=registrations,
                confirmation_queued=True,
            )
        )
    invalidate_series_registration_caches_on_commit()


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
