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


def _insert_event_registration_once(registration: Any) -> bool:
    """Insert a new ``EventRegistration`` in one statement without a savepoint."""

    from community_base.events.models import EventRegistration
    from django.db.models.constants import OnConflict
    from django.db.models.sql import InsertQuery

    query = InsertQuery(
        EventRegistration,
        on_conflict=OnConflict.IGNORE,
        unique_fields=[
            EventRegistration._meta.get_field("event"),
            EventRegistration._meta.get_field("normalized_email"),
        ],
    )
    query.insert_values(EventRegistration._meta.concrete_fields, [registration])
    connection = connections[DEFAULT_DB_ALIAS]
    ((sql, params),) = query.get_compiler(using=DEFAULT_DB_ALIAS).as_sql()
    sql = f"{sql} RETURNING {connection.ops.quote_name(EventRegistration._meta.pk.column)}"
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchone() is not None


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
    if _can_precheck_email_on_replica():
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
        created = _insert_event_registration_once(registration)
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
            EventRegistrationMeta.objects.bulk_create(
                [EventRegistrationMeta(registration=registration, **meta_defaults)]
            )
        else:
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
