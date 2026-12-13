"""The configured default hosts attend every published upcoming event as a normal seat.

AI Shipping Labs' ``events.services.host_registration`` is the reference: the
host's verified account gets an ordinary confirmed ``EventRegistration`` when
the event is published, the normal "you're registered" email, and from then
on every email a confirmed attendee gets -- the reminders at the event's
configured intervals (:mod:`event_registrants.registrant_mail`), and the
package's cancellation notice.  There is no host-only mail: the host's seat
goes through the same planner, claim, sender, template and context (the Zoom
join link included) as anyone else's.

Each :class:`~event_registrants.models.DefaultEventHost` names the speaker
profile (``events.Host``) that gets the ``role="host"`` link, and the verified
address whose account holds the seat.

The minute schedule (:data:`SCHEDULE_NAME`, on the worker's local allowlist)
does two things:

* reconciles every published upcoming event: host link plus seat, and the
  confirmation for a seat it creates.  An existing seat of the host's -- by
  account or address, in any state -- is left alone: a host who registered
  themselves keeps that one seat and gets no second email, and a host who
  cancelled stays cancelled.
* runs the attendee reminder planner restricted to the hosts' seats, and
  claims and queues only those seats' due reminders.  The attendee planner
  (``event_registrants.plan_reminders.every_5_minutes``) is activated
  separately; when it is, both plan the same ``EventReminder`` rows (unique per
  seat, version and interval) and queue the same per-reminder job key, so the
  host still gets each reminder once.

Seats for events that were already upcoming when this shipped were written
silently by migration ``0022``: their publication -- and so the confirmation
-- had passed, and a reminder moment before a seat's creation is never
replayed.
"""

from __future__ import annotations

from typing import Any

from community_base.events.models import Event, EventHost, EventRegistration
from community_base.jobs import registry
from community_base.jobs.runner import PermanentJobError
from django.conf import settings
from django.db import IntegrityError, connections, transaction
from django.db.models import Max, Q
from django.utils import timezone

from event_registrants import registrant_mail
from event_registrants.models import DefaultEventHost, EventRegistrationMeta
from events.lifecycle import PUBLISHED_STATUSES
from events.publication import completeness_gaps


def _precheck_db() -> str:
    """Use the local standby for read-only prechecks outside a transaction."""

    if "replica" in settings.DATABASES and not connections["default"].in_atomic_block:
        return "replica"
    return "default"


PLAN_HANDLER = "event_registrants.plan_host_reminders"
SCHEDULE_NAME = "event_registrants.plan_host_reminders.every_minute"
#: ``acquisition_metadata["source"]`` of a seat written for a default host.
SEAT_SOURCE = "default-event-host"


def default_hosts(*, using: str | None = "default") -> list[DefaultEventHost]:
    queryset = DefaultEventHost.objects.select_related("email_address__user").filter(
        host__is_active=True
    )
    if using is not None:
        queryset = queryset.using(using)
    return list(queryset)


def _can_hold_seat(default: DefaultEventHost) -> bool:
    address = default.email_address
    return bool(address.verified and address.user.is_active and address.email.strip())


def host_seats(hosts: list[DefaultEventHost] | None = None) -> Q | None:
    """The seats that belong to a default host: by account or by address."""

    hosts = default_hosts() if hosts is None else hosts
    eligible = [default for default in hosts if _can_hold_seat(default)]
    if not eligible:
        return None
    return Q(user_id__in=[default.email_address.user_id for default in eligible]) | Q(
        normalized_email__in=[default.email_address.email.strip().lower() for default in eligible]
    )


def _holds_seat(event: Event, default: DefaultEventHost) -> bool:
    address = default.email_address
    return (
        EventRegistration.objects.filter(event=event)
        .filter(Q(user_id=address.user_id) | Q(normalized_email=address.email.strip().lower()))
        .exists()
    )


def _ensure_host_link(event: Event, host_id: int) -> None:
    links = event.event_host_links
    if links.filter(host_id=host_id, role="host").exists():
        return
    last = links.aggregate(last=Max("position"))["last"]
    EventHost.objects.create(
        event=event, host_id=host_id, role="host", position=0 if last is None else last + 1
    )


def _create_seat(event: Event, default: DefaultEventHost, now) -> EventRegistration | None:
    if _holds_seat(event, default):
        return None
    address = default.email_address
    user = address.user
    try:
        with transaction.atomic():
            seat = EventRegistration.objects.create(
                event=event,
                user=user,
                original_email=address.email.strip(),
                normalized_email=address.email.strip().lower(),
                display_name=(user.get_full_name() or user.username or "").strip()[:200],
                status=EventRegistration.Status.CONFIRMED,
                verified_at=now,
                acquisition_metadata={"source": SEAT_SOURCE},
            )
            EventRegistrationMeta.objects.create(registration=seat)
    except IntegrityError:
        return None
    return seat


def assign_default_hosts(
    *, event_id: int | None = None, hosts: list[DefaultEventHost] | None = None
) -> int:
    """Host link and seat on every published upcoming event; return seats created.

    A created seat gets the normal confirmation (once per seat version).
    """

    now = timezone.now()
    precheck_db = _precheck_db()
    precheck_hosts = default_hosts(using=precheck_db) if hosts is None else hosts
    if not precheck_hosts:
        return 0
    upcoming_precheck = Event.objects.using(precheck_db).filter(
        status__in=PUBLISHED_STATUSES, start_datetime__gt=now
    )
    if event_id is not None:
        upcoming_precheck = upcoming_precheck.filter(pk=event_id)
    ids = set(upcoming_precheck.values_list("pk", flat=True))
    if not ids:
        return 0
    # One statement per relation for all hosts, not one per host: the
    # per-minute planner runs inside POST /internal/jobs/run.  Filter
    # registrations to the default hosts in SQL so PostgreSQL uses the
    # (event_id, user_id) / (event_id, normalized_email) indexes instead
    # of transferring every attendee of every upcoming event every minute.
    linked_by_event: dict[int, set[int]] = {}
    for event_pk, host_pk in (
        EventHost.objects.using(precheck_db)
        .filter(event_id__in=ids, role="host")
        .values_list("event_id", "host_id")
    ):
        linked_by_event.setdefault(event_pk, set()).add(host_pk)
    seated_by_user: dict[int, set[int]] = {}
    seated_by_email: dict[str, set[int]] = {}
    eligible = [default for default in precheck_hosts if _can_hold_seat(default)]
    if eligible:
        wanted_users = {default.email_address.user_id for default in eligible}
        wanted_emails = {default.email_address.email.strip().lower() for default in eligible}
        host_seat_filter = Q(user_id__in=wanted_users) | Q(normalized_email__in=wanted_emails)
        for event_pk, user_id, email in (
            EventRegistration.objects.using(precheck_db)
            .filter(event_id__in=ids)
            .filter(host_seat_filter)
            .values_list("event_id", "user_id", "normalized_email")
        ):
            if user_id in wanted_users:
                seated_by_user.setdefault(user_id, set()).add(event_pk)
            normalized = (email or "").lower()
            if normalized in wanted_emails:
                seated_by_email.setdefault(normalized, set()).add(event_pk)
    host_ids = {default.host_id for default in precheck_hosts}
    todo: set[int] = set()
    for event_pk in ids:
        if not host_ids <= linked_by_event.get(event_pk, set()):
            todo.add(event_pk)
    for default in eligible:
        address = default.email_address
        seated = seated_by_user.get(address.user_id, set()) | seated_by_email.get(
            address.email.strip().lower(), set()
        )
        todo |= ids - seated
    if not todo:
        return 0
    upcoming = Event.objects.using("default").filter(
        status__in=PUBLISHED_STATUSES, start_datetime__gt=now
    )
    if event_id is not None:
        upcoming = upcoming.filter(pk=event_id)
    created = 0
    for pk in sorted(todo):
        with transaction.atomic():
            event = upcoming.select_for_update().filter(pk=pk).first()
            if event is None or completeness_gaps(event):
                continue
            # Revalidate host eligibility on primary inside the write transaction
            # so replication lag after host removal, user deactivation, or email
            # revocation cannot create a confirmed seat or send confirmation mail.
            primary_hosts = default_hosts(using="default")
            for default in primary_hosts:
                _ensure_host_link(event, default.host_id)
                if not _can_hold_seat(default):
                    continue
                seat = _create_seat(event, default, now)
                if seat is not None:
                    registrant_mail.send_registration_confirmed(seat)
                    created += 1
    return created


def plan_host_reminders(*, now=None) -> int:
    """Assign hosts, then plan, claim and queue the hosts' due reminders."""

    precheck_db = _precheck_db()
    precheck_hosts = default_hosts(using=precheck_db)
    assign_default_hosts(hosts=precheck_hosts)
    precheck_seats = host_seats(precheck_hosts)
    if precheck_seats is None:
        return 0
    current = now or timezone.now()
    if not registrant_mail.has_reminder_work(now=current, seats=precheck_seats, using=precheck_db):
        return 0
    with transaction.atomic():
        seats = host_seats(default_hosts(using="default"))
        if seats is None:
            return 0
        registrant_mail.plan_due_reminders(now=current, seats=seats)
        claimed = registrant_mail.claim_due_seat_reminders(seats, now=current)
        registrant_mail.queue_claimed_reminders(claimed)
    return len(claimed)


def plan_host_reminders_job(context: Any, payload: dict) -> None:
    del context
    if payload:
        raise PermanentJobError("invalid_host_reminder_plan_payload")
    plan_host_reminders()


def register_jobs() -> None:
    registry.register_handler(PLAN_HANDLER)(plan_host_reminders_job)
    registry.schedule(PLAN_HANDLER, "* * * * *", {}, name=SCHEDULE_NAME)
