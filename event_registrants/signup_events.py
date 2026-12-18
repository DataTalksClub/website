"""Register a cohort's confirmed signups for its kickoff and series events.

A cohort names its kickoff event and an optional event series in one
``CohortSignupEvents`` row (Studio "Signup events").  When a course
registration for that cohort becomes a *confirmed signup* -- the address is
confirmed, the registration is approved (an application only once an
operator or the nightly policy approves it) and it belongs to an account --
the learner gets a normal confirmed seat at each linked event that

* is published (``events.lifecycle.is_published``: never a draft, cancelled
  or archived event),
* has not started yet,
* the account may access (``required_level``) and that still has room.

The kickoff and the series occurrences are one de-duplicated set.  A seat the
person already holds for an event -- in any state, including one they
explicitly cancelled -- is left exactly as it is.  The seat is the same row
the event page's one-click member registration writes (account address,
account name, ``verified_at``, an empty ``EventRegistrationMeta``), so the
reminder planner picks it up like any other.  No newsletter or sponsor
consent is recorded: neither question was asked.

Mail: at most one "you're registered" email per course registration, for the
soonest seat it created (idempotency key on the course registration), so a
cohort with a long series never floods an inbox; every seat still gets the
event's normal reminders.

Triggers (``queue_signup_events``) run after the signup commits as a durable,
retryable job keyed per registration and trigger stage, so a retry or a
repeated click never creates a second seat or a second email, and a failure
here never fails the signup itself.

Events published or attached to the series after a learner signed up are
handled by the separate cohort invitation, even if this signup job runs late.
Standing series registration is independent of these course signup seats.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from community_base.events.audiences import INVITE_AUDIENCES_HANDLER
from community_base.events.models import Event, EventRegistration
from community_base.jobs.dispatch import hash_key
from community_base.jobs.models import JobIntent
from community_base.jobs.registry import JobContext, JobPayload, register_handler
from community_base.jobs.runner import RetryableJobError
from community_base.kernel.access import can_access
from django.conf import settings
from django.db import IntegrityError, connections, transaction
from django.db.models import Q
from django.utils import timezone

from event_registrants.models import CohortSignupEvents, EventRegistrationMeta
from events.lifecycle import is_published


def _precheck_db() -> str:
    """Use the local standby for read-only prechecks outside a transaction."""

    if "replica" in settings.DATABASES and not connections["default"].in_atomic_block:
        return "replica"
    return "default"


def _invalidate_event_registration_caches() -> None:
    """One batched cache invalidation for a bulk ``EventRegistration`` insert.

    ``EventRegistration.objects.bulk_create`` skips per-row ``post_save``
    signals, which otherwise fire ~15 Redis calls per seat across
    ``EventRegistration`` and ``EventRegistrationMeta``.  Calling the cache
    hooks once after the bulk insert preserves exact invalidation semantics in
    O(1) cache round trips.
    """

    from core.page_cache import _handle_model_write
    from core.ttl_cache import invalidate_ttl_caches_for_model
    from events.queries import invalidate_event_record_caches

    invalidate_event_record_caches()
    invalidate_ttl_caches_for_model(EventRegistration)
    _handle_model_write(sender=EventRegistration)


logger = logging.getLogger(__name__)

HANDLER = "event_registrants.cohort_signup_events"
MAX_ATTEMPTS = 5
#: ``acquisition_metadata["source"]`` of a seat this module wrote.  Not an
#: import source, so reminders are planned for it as for any member seat.
SEAT_SOURCE = "course-signup"
MAIL_KEY_PREFIX = "cohort-signup-event-confirmed"
ACTIVE_SEAT_STATUSES = (
    EventRegistration.Status.PENDING_VERIFICATION,
    EventRegistration.Status.CONFIRMED,
)


@dataclass
class SignupEventsResult:
    """What one run did, by event id; never carries a personal value."""

    reason: str = ""
    registered: list[int] = field(default_factory=list)
    existing: list[int] = field(default_factory=list)
    skipped: list[int] = field(default_factory=list)
    failed: list[int] = field(default_factory=list)
    mailed: int | None = None


# --- which signups and which events ----------------------------------------------


def registration_is_confirmed_signup(registration: Any) -> bool:
    """Confirmed address, approved, tied to an account and a cohort."""

    from courses.models.cohort import CourseRegistration

    return bool(
        registration.user_id
        and registration.course_id
        and registration.email_confirmed
        and registration.status == CourseRegistration.Status.APPROVED
    )


def event_accepts_signup_seat(event: Event, user: Any, *, now=None) -> bool:
    """Published, not started, accessible to ``user``, not full and not referral-gated.

    An event with a referral rule (``events.registration_rules``) seats people
    only through its own page, so a course signup never registers anyone for it.
    """

    from events.registration_rules import is_gated

    now = now or timezone.now()
    if not is_published(event) or event.start_datetime <= now:
        return False
    if not can_access(user, event):
        return False
    if is_gated(event):
        return False
    if event.max_participants:
        taken = EventRegistration.objects.filter(
            event=event, status__in=ACTIVE_SEAT_STATUSES
        ).count()
        if taken >= event.max_participants:
            return False
    return True


def linked_events(link: CohortSignupEvents | None, *, using: str | None = None) -> list[Event]:
    """Every event the link names (kickoff first, then the series), each once."""

    if link is None:
        return []
    query = Q()
    if link.kickoff_event_id:
        query |= Q(pk=link.kickoff_event_id)
    if link.event_series_id:
        query |= Q(event_series_id=link.event_series_id)
    if not query:
        return []
    events_qs = Event.objects
    if using is not None:
        events_qs = events_qs.using(using)
    fetched = list(
        events_qs.select_related("operator_config").filter(query).order_by("start_datetime", "pk")
    )
    events: dict[int, Event] = {}
    if link.kickoff_event_id:
        for event in fetched:
            if event.pk == link.kickoff_event_id:
                events[event.pk] = event
                break
    for event in fetched:
        events.setdefault(event.pk, event)
    return list(events.values())


def upcoming_linked_events(link: CohortSignupEvents | None, *, now=None) -> list[Event]:
    """The linked events a signup made now could join, soonest first."""

    now = now or timezone.now()
    return sorted(
        (
            event
            for event in linked_events(link)
            if is_published(event) and event.start_datetime > now
        ),
        key=lambda event: (event.start_datetime, event.pk),
    )


def cohort_link(cohort_id: int | None, *, using: str | None = None) -> CohortSignupEvents | None:
    if not cohort_id:
        return None
    qs = CohortSignupEvents.objects.all()
    if using is not None:
        qs = qs.using(using)
    return qs.filter(cohort_id=cohort_id).first()


# --- the seat ---------------------------------------------------------------------


def _holds_seat(event: Event, user: Any, normalized_email: str) -> bool:
    """Any seat, in any state (a cancelled one included), by account or address."""

    return (
        EventRegistration.objects.filter(event=event)
        .filter(Q(user=user) | Q(normalized_email=normalized_email))
        .exists()
    )


def _create_seat(event: Event, user: Any, registration_id: int, now) -> tuple[str, Any]:
    """One event, its own transaction: ``(outcome, seat)``.

    The event row is locked first, so two runs for the same person and event
    queue up; the second finds the first one's seat.  The unique
    (event, address) / (event, account) constraints are the last word.
    """

    email = (user.email or "").strip()
    normalized_email = email.lower()
    if not normalized_email:
        return "skipped", None
    with transaction.atomic():
        locked = (
            Event.objects.select_for_update(of=("self",))
            .select_related("operator_config")
            .filter(pk=event.pk)
            .first()
        )
        if locked is None or not event_accepts_signup_seat(locked, user, now=now):
            return "skipped", None
        if _holds_seat(locked, user, normalized_email):
            return "existing", None
        display_name = (user.get_full_name() or user.username or "").strip()[:200]
        try:
            with transaction.atomic():
                seat = EventRegistration.objects.create(
                    event=locked,
                    user=user,
                    original_email=email,
                    normalized_email=normalized_email,
                    display_name=display_name,
                    status=EventRegistration.Status.CONFIRMED,
                    verified_at=now,
                    acquisition_metadata={
                        "source": SEAT_SOURCE,
                        "course_registration_id": registration_id,
                    },
                )
        except IntegrityError:
            return "existing", None
        EventRegistrationMeta.objects.create(registration=seat)
    return "registered", seat


_DEFAULT_HOLDS_SEAT = _holds_seat
_DEFAULT_CREATE_SEAT = _create_seat


def _create_seats_batched(
    events: list[Event],
    user: Any,
    registration_id: int,
    now,
    result: SignupEventsResult,
) -> list[EventRegistration]:
    """Lock, validate and bulk-insert all pending seats in one transaction.

    Replaces N per-event savepoint + lock + exists + create + meta + ~15-cache
    loops with one ``SELECT ... FOR UPDATE``, one existing-seat check, one
    grouped capacity count (if any event is capped), one ``bulk_create`` per
    table, and one batched cache invalidation.
    """

    from django.db.models import Count

    from events.registration_rules import is_gated

    email = (user.email or "").strip()
    normalized_email = email.lower()
    if not normalized_email:
        for event in events:
            result.skipped.append(event.pk)
        return []

    display_name = (user.get_full_name() or user.username or "").strip()[:200]
    ordered_pks = [event.pk for event in events]
    with transaction.atomic():
        locked_by_pk = {
            locked.pk: locked
            for locked in (
                Event.objects.select_for_update(of=("self",))
                .select_related("operator_config")
                .filter(pk__in=ordered_pks)
                .order_by("pk")
            )
        }
        locked_ids = list(locked_by_pk)
        existing_ids: set[int] = set()
        if locked_ids:
            existing_ids = set(
                EventRegistration.objects.filter(event_id__in=locked_ids)
                .filter(Q(user=user) | Q(normalized_email=normalized_email))
                .values_list("event_id", flat=True)
            )
        capped_locked_ids = [
            pk
            for pk, locked in locked_by_pk.items()
            if locked.max_participants and pk not in existing_ids
        ]
        taken_by_pk: dict[int, int] = {}
        if capped_locked_ids:
            taken_by_pk = dict(
                EventRegistration.objects.filter(
                    event_id__in=capped_locked_ids, status__in=ACTIVE_SEAT_STATUSES
                )
                .values("event_id")
                .annotate(seats=Count("pk"))
                .values_list("event_id", "seats")
            )

        to_create: list[EventRegistration] = []
        for event in events:
            locked = locked_by_pk.get(event.pk)
            if (
                locked is None
                or not is_published(locked)
                or locked.start_datetime <= now
                or not can_access(user, locked)
                or is_gated(locked)
            ):
                result.skipped.append(event.pk)
                continue
            if locked.pk in existing_ids:
                result.existing.append(locked.pk)
                continue
            if locked.max_participants and taken_by_pk.get(locked.pk, 0) >= locked.max_participants:
                result.skipped.append(locked.pk)
                continue
            to_create.append(
                EventRegistration(
                    event=locked,
                    user=user,
                    original_email=email,
                    normalized_email=normalized_email,
                    display_name=display_name,
                    status=EventRegistration.Status.CONFIRMED,
                    verified_at=now,
                    acquisition_metadata={
                        "source": SEAT_SOURCE,
                        "course_registration_id": registration_id,
                    },
                )
            )

        if not to_create:
            return []

        EventRegistration.objects.bulk_create(to_create, ignore_conflicts=True)
        requested_ids = [row.event_id for row in to_create]
        created_by_event: dict[int, EventRegistration] = {}
        for seat in (
            EventRegistration.objects.select_related("event", "user")
            .filter(
                event_id__in=requested_ids,
                user=user,
                status=EventRegistration.Status.CONFIRMED,
                verified_at=now,
            )
            .order_by("event__start_datetime", "event_id")
        ):
            meta = seat.acquisition_metadata or {}
            if (
                meta.get("source") == SEAT_SOURCE
                and meta.get("course_registration_id") == registration_id
            ):
                created_by_event[seat.event_id] = seat

        new_seats: list[EventRegistration] = []
        for event_id in requested_ids:
            seat = created_by_event.get(event_id)
            if seat is None:
                result.existing.append(event_id)
            else:
                result.registered.append(event_id)
                new_seats.append(seat)

        if new_seats:
            EventRegistrationMeta.objects.bulk_create(
                [EventRegistrationMeta(registration=seat) for seat in new_seats],
                ignore_conflicts=True,
            )
            _send_one_confirmation(new_seats[0], registration_id)
            result.mailed = new_seats[0].event_id
            _invalidate_event_registration_caches()
        return new_seats


def _send_one_confirmation(seat: Any, registration_id: int) -> None:
    """The normal event confirmation, once per course registration."""

    from community_base.mail.models import EmailDelivery

    from course_management.package_mail import mail_idempotency_key, send_package_mail
    from event_registrants.registrant_mail import (
        CONFIRMED_PURPOSE,
        MAIL_CATEGORY,
        confirmed_context,
        mail_sender_kwargs,
    )

    key = mail_idempotency_key(MAIL_KEY_PREFIX, str(registration_id))
    if EmailDelivery.objects.filter(idempotency_key=key).exists():
        # A retry, or a later run that added a seat: the one email went out.
        return
    send_package_mail(
        purpose=CONFIRMED_PURPOSE,
        to=seat.normalized_email,
        context=confirmed_context(seat),
        idempotency_key=key,
        category=MAIL_CATEGORY,
        user=seat.user,
        **mail_sender_kwargs(seat.event),
    )


def register_signup_events(
    registration_id: int, *, now=None, signup_cutoff=None
) -> SignupEventsResult:
    """Give a confirmed signup its seats; idempotent, one event at a time.

    A failure on one event is logged and recorded in ``failed``; the other
    events still get their seats, and the caller (the job) retries the run,
    which only adds what is still missing.
    """

    from courses.models.cohort import CourseRegistration

    now = now or timezone.now()
    precheck_db = _precheck_db()
    registration = (
        CourseRegistration.objects.select_related("user").filter(pk=registration_id).first()
    )
    if registration is None:
        return SignupEventsResult(reason="missing_registration")
    if not registration_is_confirmed_signup(registration):
        return SignupEventsResult(reason="not_confirmed_signup")
    user = registration.user
    if user is None or not getattr(user, "is_active", True):
        return SignupEventsResult(reason="no_account")
    link = cohort_link(registration.course_id, using=precheck_db)
    if link is None:
        return SignupEventsResult(reason="no_linked_events")
    result = SignupEventsResult(reason="done")
    events = linked_events(link, using=precheck_db)
    if signup_cutoff is not None:
        events = [
            event
            for event in events
            if event.published_at is None or event.published_at <= signup_cutoff
        ]
    new_seats = []
    # Pure-Python filters first (status, clock, access): a series with past,
    # draft or cancelled occurrences settles those without touching the
    # database.  ``linked_events`` already selected ``operator_config``, so
    # ``is_gated`` costs zero queries.  Only live series occurrences check
    # ``JobIntent`` by unique ``key_hash`` (O(k) index lookup instead of a
    # table scan).  Then one query for the seats this account already holds
    # and one grouped count for the capped events, instead of an EXISTS and a
    # COUNT per event inside POST /internal/jobs/run.  The locked path in
    # ``_create_seat`` still rechecks everything before writing, so a
    # concurrent run stays idempotent; this only skips work already decided.
    from events.lifecycle import is_published
    from events.registration_rules import is_gated

    live = []
    for event in events:
        if not is_published(event) or event.start_datetime <= now:
            result.skipped.append(event.pk)
        else:
            live.append(event)
    if signup_cutoff is not None and link.event_series_id is not None and live:
        # A newly joined occurrence can have an older publication date when
        # the operator attaches it already published. Its invitation intent
        # records when it joined the cohort's series.
        key_to_event = {
            hash_key(f"{INVITE_AUDIENCES_HANDLER}:{event.pk}:{link.event_series_id}"): event.pk
            for event in live
        }
        newly_joined = {
            key_to_event[key_hash]
            for key_hash in JobIntent.objects.filter(
                key_hash__in=list(key_to_event),
                created_at__gt=signup_cutoff,
            ).values_list("key_hash", flat=True)
        }
        if newly_joined:
            live = [event for event in live if event.pk not in newly_joined]
    candidates = []
    for event in live:
        if is_gated(event) or not can_access(user, event):
            result.skipped.append(event.pk)
        else:
            candidates.append(event)
    email = (user.email or "").strip().lower()
    event_ids = [event.pk for event in candidates]
    held_ids: set[int] = set()
    if event_ids and email:
        held_ids = set(
            EventRegistration.objects.using(precheck_db)
            .filter(event_id__in=event_ids)
            .filter(Q(user=user) | Q(normalized_email=email))
            .values_list("event_id", flat=True)
        )
    taken: dict[int, int] = {}
    capped_ids = [event.pk for event in candidates if event.max_participants]
    if capped_ids:
        from django.db.models import Count

        taken = dict(
            EventRegistration.objects.using(precheck_db)
            .filter(event_id__in=capped_ids, status__in=ACTIVE_SEAT_STATUSES)
            .values("event_id")
            .annotate(seats=Count("pk"))
            .values_list("event_id", "seats")
        )
    ordered_candidates = sorted(candidates, key=lambda item: (item.start_datetime, item.pk))
    pending: list[Event] = []
    for event in ordered_candidates:
        if event.pk in held_ids:
            result.existing.append(event.pk)
            continue
        if event.max_participants and taken.get(event.pk, 0) >= event.max_participants:
            result.skipped.append(event.pk)
            continue
        pending.append(event)

    use_batched = _create_seat is _DEFAULT_CREATE_SEAT and _holds_seat is _DEFAULT_HOLDS_SEAT
    if pending and use_batched:
        try:
            _create_seats_batched(pending, user, registration.pk, now, result)
            pending = []
        except Exception:
            logger.exception(
                "cohort_signup_events_batch_fallback",
                extra={"registration_id": registration.pk},
            )
    for event in pending:
        try:
            outcome, seat = _create_seat(event, user, registration.pk, now)
        except Exception:
            logger.exception(
                "cohort_signup_event_failed",
                extra={"registration_id": registration.pk, "event_id": event.pk},
            )
            result.failed.append(event.pk)
            continue
        getattr(result, outcome).append(event.pk)
        if seat is not None:
            new_seats.append(seat)
    if new_seats:
        # Durable mail: the delivery row commits with the seats and goes out
        # after commit; the key makes a retry replay it, never send twice.
        with transaction.atomic():
            _send_one_confirmation(new_seats[0], registration.pk)
        result.mailed = new_seats[0].event_id
    logger.info(
        "cohort_signup_events",
        extra={
            "registration_id": registration.pk,
            "cohort_id": registration.course_id,
            "registered": len(result.registered),
            "existing": len(result.existing),
            "skipped": len(result.skipped),
            "failed": len(result.failed),
        },
    )
    return result


# --- the triggers -----------------------------------------------------------------


def cohort_has_signup_events(cohort_id: Any) -> bool:
    """Whether the cohort links any events; read once per request.

    A caller that reads it before its transaction (the onboarding confirm,
    intake 3ce11420) moves the read to the standby.
    """

    from core.request_cache import memoized

    if cohort_id is None:
        return False
    return memoized(
        ("event_registrants.cohort_has_signup_events", cohort_id),
        lambda: CohortSignupEvents.objects.filter(cohort_id=cohort_id).exists(),
    )


def queue_signup_events(registration: Any, *, stage: str) -> None:
    """Queue the seats for a registration that just became a confirmed signup.

    Called inside the transaction that confirmed or approved it; the job runs
    after that commits.  A registration that is not a confirmed signup yet (an
    application waiting for review) or whose cohort links no events queues
    nothing.  ``stage`` keys the job per decision point, so a repeated click
    or approval replays the first job instead of running again.  Never raises:
    a queueing failure must not undo the signup.
    """

    try:
        if not registration_is_confirmed_signup(registration):
            return
        if not cohort_has_signup_events(registration.course_id):
            return
        from courses.services.registration_flow import insert_job_intent_once

        # One INSERT ... ON CONFLICT DO NOTHING in the caller's transaction
        # instead of a savepoint, a read, a savepoint, the INSERT and two
        # releases (intake 3ce11420); the key still replays the first job.
        insert_job_intent_once(
            HANDLER,
            f"cohort-signup-events:{registration.pk}:{stage}",
            {"registration_id": registration.pk},
            max_attempts=MAX_ATTEMPTS,
        )
    except Exception:
        logger.exception(
            "cohort_signup_events_queue_failed", extra={"registration_id": registration.pk}
        )


def queue_signup_events_for_ids(registration_ids, *, stage: str) -> None:
    from courses.models.cohort import CourseRegistration

    for registration in CourseRegistration.objects.filter(pk__in=list(registration_ids)):
        queue_signup_events(registration, stage=stage)


def run_signup_events_job(context: JobContext, payload: JobPayload) -> None:
    registration_id = payload.get("registration_id")
    if not isinstance(registration_id, int) or isinstance(registration_id, bool):
        raise ValueError("invalid_registration_id")
    cutoff = None
    if context is not None:
        cutoff = JobIntent.objects.values_list("created_at", flat=True).get(pk=context.job_id)
    result = register_signup_events(registration_id, signup_cutoff=cutoff)
    if result.failed:
        raise RetryableJobError("cohort_signup_events_failed")


def register_jobs() -> None:
    register_handler(HANDLER)(run_signup_events_job)


# --- the operator's link ------------------------------------------------------------


class SignupEventsConflict(ValueError):
    """The kickoff event already belongs to another cohort."""


def set_cohort_signup_events(cohort, *, kickoff_event, event_series, user=None):
    """Write the cohort's kickoff/series link; refuse another cohort's event.

    Only future signups are affected: nothing is registered or unregistered
    for the people who already signed up.
    """

    from event_registrants.models import EventCohort

    if kickoff_event is not None:
        other = (
            EventCohort.objects.filter(event=kickoff_event)
            .exclude(cohort=cohort)
            .select_related("cohort")
            .first()
        )
        if other is not None:
            raise SignupEventsConflict(f"This event belongs to the cohort {other.cohort.title}.")
    link, _created = CohortSignupEvents.objects.update_or_create(
        cohort=cohort,
        defaults={
            "kickoff_event": kickoff_event,
            "event_series": event_series,
            "updated_by": user if getattr(user, "is_authenticated", False) else None,
        },
    )
    logger.info(
        "cohort_signup_events_set",
        extra={
            "cohort_id": cohort.pk,
            "kickoff_event_id": link.kickoff_event_id,
            "event_series_id": link.event_series_id,
        },
    )
    return link
