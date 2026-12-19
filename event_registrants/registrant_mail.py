"""Mail to a person holding a confirmed seat: "you're registered" and the reminders.

Two purposes, both in ``email_templates/``:

``event-registration-confirmed``
    Sent once per seat (per registration version) at the moment the seat
    becomes confirmed through the site: a signed-in visitor's one-click
    registration, or the link in the "confirm your registration" email.  The
    signed-in view calls :func:`send_registration_confirmed`; the emailed link
    queues :func:`queue_registration_confirmed`, whose durable job
    ``event_registrants.registration_confirmed`` calls it in the worker.
    Nothing else does, so a row written by an import script (Luma, Eventbrite, the Academy
    sessions move) never triggers it.

``event-reminder``
    Sent before the event at each of the event's reminder intervals
    (``EventOperatorConfig.reminder_intervals``, default ``24h,20m``, edited
    with ``dtc events reminders``).  :func:`plan_due_reminders` runs every five
    minutes as the durable job ``event_registrants.plan_reminders`` (a
    registered schedule, synced to Relay by ``manage.py sync_relay_schedules``
    and executed by the worker): it writes the package ``EventReminder`` row
    for each interval that has come due, claims the due rows and queues one
    ``event_registrants.send_reminder`` job per row.

Both carry the event's title, its date and time in the registrant's timezone
(the registration's, else the account's preferred one, else Berlin), the event
page and an "Add to calendar" link.  The Zoom join link -- private, the event's
``zoom_join_url`` -- is added only for a Zoom event and only to a confirmed
seat.

Imported Academy seats do not get a confirmation on import. The site owns
their reminders from the Academy handoff onward. An interval whose scheduled
time preceded the handoff is not replayed.
"""

from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode, urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from community_base.events.reminder_engine import (
    format_reminder_content,
)
from community_base.events.reminder_engine import (
    parse_interval as _shared_parse_interval,
)
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from event_registrants.sender import mail_sender_kwargs

CONFIRMED_PURPOSE = "event-registration-confirmed"
REMINDER_PURPOSE = "event-reminder"
STREAM_CALENDAR_PURPOSE = "event-stream-calendar-update"
MAIL_CATEGORY = "events"
DEFAULT_TIMEZONE = "Europe/Berlin"
#: ``acquisition_metadata["source"]`` values written by import scripts.
IMPORTED_SOURCES = frozenset({"academy-sessions"})
# The legacy Academy reminder worker was retired on 15 December 2026.
ACADEMY_REMINDER_CUTOVER = datetime(2026, 12, 15, 9, tzinfo=UTC)
#: The fallback when an event has no ``EventOperatorConfig`` row; the same
#: default ``events.admin_services`` reports.
DEFAULT_REMINDER_INTERVALS: tuple[str, ...] = ("24h", "20m")
PLAN_HANDLER = "event_registrants.plan_reminders"
SEND_HANDLER = "event_registrants.send_reminder"
CONFIRMED_HANDLER = "event_registrants.registration_confirmed"
VERIFICATION_HANDLER = "event_registrants.seat_verification"
STREAM_CALENDAR_HANDLER = "event_registrants.stream_calendar_update"
STREAM_CALENDAR_PAGE_SIZE = 50
#: The package's own reminder schedule.  It plans fixed 24h/20m reminders for
#: every event and sends a purpose this site has no template for; the site's
#: planner above replaces it, so the site drops it from the registry.
PACKAGE_REMINDER_SCHEDULE = "events.plan_reminders.every_15_minutes"

logger = logging.getLogger(__name__)

_INTERVAL = re.compile(r"^(\d{1,4})([dhm])$")
_UNITS = {"d": "days", "h": "hours", "m": "minutes"}


# --- who and what -----------------------------------------------------------------


def is_imported(registration: Any) -> bool:
    return (registration.acquisition_metadata or {}).get("source") in IMPORTED_SOURCES


def _website_owns_reminder(registration: Any, scheduled_for: datetime) -> bool:
    return not is_imported(registration) or scheduled_for >= ACADEMY_REMINDER_CUTOVER


def parse_interval(value: str) -> timedelta | None:
    return _shared_parse_interval(value)


def reminder_intervals(event: Any) -> dict[str, timedelta]:
    """The event's reminder intervals, ``{}`` when its reminders are off."""

    from community_base.events.models import Event
    from django.core.exceptions import ObjectDoesNotExist

    from .models import EventOperatorConfig

    if isinstance(event, Event) and Event.operator_config.is_cached(event):
        try:
            config = event.operator_config
        except ObjectDoesNotExist:
            config = None
    else:
        config = (
            EventOperatorConfig.objects.filter(event=event)
            .only("reminders_enabled", "reminder_intervals")
            .first()
        )
    if config is not None and not config.reminders_enabled:
        return {}
    labels = (config.reminder_intervals if config is not None else None) or list(
        DEFAULT_REMINDER_INTERVALS
    )
    parsed = {str(label): parse_interval(label) for label in labels}
    return {label: delta for label, delta in parsed.items() if delta is not None}


def registrant_timezone(registration: Any) -> ZoneInfo:
    user = registration.user
    for name in (registration.timezone, getattr(user, "preferred_timezone", "") if user else ""):
        if name:
            try:
                return ZoneInfo(str(name).strip())
            except (ZoneInfoNotFoundError, ValueError):
                continue
    return ZoneInfo(DEFAULT_TIMEZONE)


def event_when(event: Any, zone: ZoneInfo) -> str:
    """``Monday 30 November 2026, 17:00–18:00 (Europe/Berlin)``."""

    start = event.start_datetime.astimezone(zone)
    end = event.effective_end_datetime.astimezone(zone)
    day = f"{start:%A} {start.day} {start:%B %Y}"
    if end.date() == start.date():
        return f"{day}, {start:%H:%M}–{end:%H:%M} ({zone.key})"
    return f"{day}, {start:%H:%M} ({zone.key})"


def _site_url() -> str:
    return str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")


def event_page_url(event: Any) -> str:
    from events.identity import canonical_detail_path

    return f"{_site_url()}{canonical_detail_path(event)}"


def join_url_for(registration: Any) -> str:
    """The private join link, only for a confirmed seat at a Zoom event."""

    from community_base.events.models import EventRegistration

    event = registration.event
    if registration.status != EventRegistration.Status.CONFIRMED:
        return ""
    if event.platform != "zoom" or not event.zoom_join_url:
        return ""
    return str(event.zoom_join_url)


def google_calendar_url(event: Any, *, page_url: str, join_url: str) -> str:
    stamp = "%Y%m%dT%H%M%SZ"
    start = event.start_datetime.astimezone(ZoneInfo("UTC"))
    end = event.effective_end_datetime.astimezone(ZoneInfo("UTC"))
    details = f"Event page: {page_url}"
    if join_url:
        details = f"Join on Zoom: {join_url}\n{details}"
    query = urlencode(
        {
            "action": "TEMPLATE",
            "text": event.title,
            "dates": f"{start.strftime(stamp)}/{end.strftime(stamp)}",
            "details": details,
            "location": join_url or page_url,
        }
    )
    return f"https://calendar.google.com/calendar/render?{query}"


def seat_context(registration: Any) -> dict[str, str]:
    event = registration.event
    page_url = event_page_url(event)
    join_url = join_url_for(registration)
    context = {
        "event_title": event.title,
        "event_when": event_when(event, registrant_timezone(registration)),
        "event_url": page_url,
        "calendar_url": google_calendar_url(event, page_url=page_url, join_url=join_url),
    }
    if join_url:
        context["join_url"] = join_url
    return context


def confirmed_context(registration: Any) -> dict[str, str]:
    """Everything the ``event-registration-confirmed`` template requires.

    Both senders of the purpose build their context here.  The cohort-signup
    sender used ``seat_context`` alone and so left out ``slack_url``, which
    the template has required since 10 December 2026: Relay answered every
    such send with HTTP 400 ``context.slack_url: required`` and 2,003
    confirmations went dead in nine days.
    """

    from course_management.public_urls import slack_join_url

    # The one confirmation carries the Join DataTalks.Club Slack button (#670).
    return {**seat_context(registration), "slack_url": slack_join_url()}


def resolve_event_join_context(delivery: Any, context: dict[str, Any]) -> None:
    """Resolve the current occurrence for delivery, including already-queued reminders."""
    if delivery.purpose not in {CONFIRMED_PURPOSE, REMINDER_PURPOSE}:
        return

    from community_base.events.models import Event

    from events.cohorts import attendee_qna_links_for

    page_url = str(context.get("event_url", ""))
    if not page_url.startswith(f"{_site_url()}/events/"):
        return
    match = re.fullmatch(r"/events/([0-9]{1,10})/[^/]+/?", urlsplit(page_url).path)
    if match is None:
        return
    event = Event.objects.select_related("event_series").filter(public_id=match[1]).first()
    if event is None:
        return
    apply_live_event_links(
        event, context, user=delivery.recipient_user, link_for=attendee_qna_links_for(event)
    )


def apply_live_event_links(
    event: Any,
    context: dict[str, Any],
    *,
    user: Any,
    link_for: Callable[[Any], Any],
    include_stream: bool = True,
) -> None:
    """Refresh join and Q&A destinations without modifying durable mail snapshots."""
    from community_base.kernel.access import can_access

    from events.lifecycle import is_published
    from events.stream_location import youtube_stream_url

    if (
        not is_published(event)
        or (user is not None and not user.is_active)
        or not can_access(user, event)
        or (event.event_series_id is not None and not can_access(user, event.event_series))
    ):
        context.pop("join_url", None)
        return
    context["event_url"] = event_page_url(event)
    if event.platform != "zoom":
        context.pop("join_url", None)
        if "calendar_url" in context:
            context["calendar_url"] = google_calendar_url(
                event, page_url=context["event_url"], join_url=""
            )
    if event.platform == "custom" and include_stream:
        stream_url = youtube_stream_url(event.location)
        if stream_url:
            context["stream_url"] = stream_url
    room = link_for(user)
    if room is not None:
        context["qna_url"] = f"{_site_url()}{room.path}"


# --- the confirmation -------------------------------------------------------------


def calendar_alternative_for(registration: Any) -> dict[str, str] | None:
    """The ICS invite for the confirmation email, or ``None`` when it cannot be built.

    The invite never blocks the confirmation itself: a failure here is logged
    and the email goes out with the Google Calendar link only.
    """

    try:
        from events.calendar_invite import generate_ics

        ics = generate_ics(registration.event, attendee_email=registration.normalized_email)
    except Exception:
        logger.warning(
            "event_calendar_invite_failed",
            extra={"event_registration_id": str(getattr(registration, "pk", ""))},
            exc_info=True,
        )
        return None
    return {
        "content": ics.decode("utf-8"),
        "method": "REQUEST",
        "name": "event.ics",
    }


def queue_stream_calendar_update(event: Any) -> None:
    """Record an attendee calendar fan-out in the same commit as the watch link."""
    from community_base.jobs import dispatch_after_commit

    key = f"{STREAM_CALENDAR_HANDLER}:{event.pk}:{event.ics_sequence}"
    dispatch_after_commit(
        STREAM_CALENDAR_HANDLER,
        key,
        {
            "event_id": event.pk,
            "sequence": event.ics_sequence,
            "cutoff": timezone.now().isoformat(),
        },
    )


@transaction.atomic
def stream_calendar_update_job(context: Any, payload: dict) -> None:
    from community_base.events.models import Event, EventRegistration, SeriesOccurrenceOptOut
    from community_base.jobs import dispatch_after_commit
    from community_base.jobs.runner import PermanentJobError, RetryableJobError, renew_lease
    from community_base.kernel.access import can_access
    from community_base.kernel.conf import get
    from django.db.models.functions import Coalesce
    from django.utils.dateparse import parse_datetime

    from core.models import MailTemplatePublication
    from course_management.package_mail import mail_idempotency_key, send_package_mail
    from events.launch_mail import launch_available
    from events.stream_location import youtube_stream_url

    event_id = payload.get("event_id")
    sequence = payload.get("sequence")
    cutoff_value = payload.get("cutoff")
    cursor = payload.get("after")
    cutoff = parse_datetime(cutoff_value) if isinstance(cutoff_value, str) else None
    if type(event_id) is not int or type(sequence) is not int or cutoff is None:
        raise PermanentJobError("invalid_stream_calendar_update_payload")
    event = Event.objects.select_related("event_series").filter(pk=event_id).first()
    if event is None or event.ics_sequence != sequence or not launch_available(event):
        return
    watch = youtube_stream_url(event.location) if event.platform == "custom" else None
    if watch is None:
        return

    seats = (
        EventRegistration.objects.filter(event=event, status=EventRegistration.Status.CONFIRMED)
        .annotate(confirmed_at=Coalesce("verified_at", "created_at"))
        .filter(confirmed_at__lte=cutoff)
        .select_related("user")
        .order_by("pk")
    )
    if cursor:
        seats = seats.filter(pk__gt=cursor)
    page = list(seats[: STREAM_CALENDAR_PAGE_SIZE + 1])
    if not page or not renew_lease(context.job_id, context.lease_token):
        return
    if (
        get("MAIL_BACKEND") == "relay"
        and not MailTemplatePublication.objects.filter(key=STREAM_CALENDAR_PURPOSE).exists()
    ):
        raise RetryableJobError("stream_calendar_update_template_not_published")

    opt_outs = SeriesOccurrenceOptOut.objects.filter(event=event).values_list(
        "user_id", "user__email"
    )
    exclusions = list(opt_outs)
    skipped_users = {user_id for user_id, _ in exclusions}
    skipped_emails = {email.strip().lower() for _, email in exclusions if email}
    sender = mail_sender_kwargs(event)
    for registration in page[:STREAM_CALENDAR_PAGE_SIZE]:
        user = registration.user
        email = registration.normalized_email.strip().lower()
        if (
            not email
            or is_imported(registration)
            or registration.user_id in skipped_users
            or email in skipped_emails
            or (
                user is not None
                and (not user.is_active or (user.email or "").strip().lower() != email)
            )
            or not can_access(user, event)
            or (event.event_series_id is not None and not can_access(user, event.event_series))
        ):
            continue
        calendar = calendar_alternative_for(registration)
        if calendar is None:
            raise RetryableJobError("stream_calendar_update_invite_unavailable")
        send_package_mail(
            purpose=STREAM_CALENDAR_PURPOSE,
            to=email,
            context={"event_title": event.title, "stream_url": watch},
            idempotency_key=mail_idempotency_key(
                STREAM_CALENDAR_PURPOSE, str(event_id), str(sequence), str(registration.pk)
            ),
            category=MAIL_CATEGORY,
            user=user,
            sender=sender.get("sender"),
            extra={**(sender.get("extra") or {}), "calendar_alternative": calendar},
        )

    if len(page) > STREAM_CALENDAR_PAGE_SIZE:
        after = str(page[STREAM_CALENDAR_PAGE_SIZE - 1].pk)
        dispatch_after_commit(
            STREAM_CALENDAR_HANDLER,
            f"{STREAM_CALENDAR_HANDLER}:{event_id}:{sequence}:{after}",
            {**payload, "after": after},
        )


def send_registration_confirmed(registration: Any):
    """Queue "you're registered" for a seat that just became confirmed.

    Once per registration version: a replay returns the first delivery.  An
    imported seat, or one that is not confirmed, gets nothing.  The email
    carries the ICS calendar invite (``calendar_alternative``, AISL parity)
    beside the Google Calendar link.
    """

    from community_base.events.models import EventRegistration

    from course_management.package_mail import mail_idempotency_key, send_package_mail

    if registration.status != EventRegistration.Status.CONFIRMED or is_imported(registration):
        return None
    sender_kwargs = mail_sender_kwargs(registration.event)
    extra = dict(sender_kwargs.get("extra") or {})
    calendar = calendar_alternative_for(registration)
    if calendar is not None:
        extra["calendar_alternative"] = calendar
    return send_package_mail(
        purpose=CONFIRMED_PURPOSE,
        to=registration.normalized_email,
        context=confirmed_context(registration),
        idempotency_key=mail_idempotency_key(
            CONFIRMED_PURPOSE, str(registration.pk), str(registration.version)
        ),
        category=MAIL_CATEGORY,
        user=registration.user,
        **{**sender_kwargs, "extra": extra or None},
    )


def queue_registration_confirmed(registration: Any) -> None:
    """Inside the seat's transaction: one durable job does the follow-ups.

    The emailed confirmation link runs on the primary, a network hop away, and
    every statement shows in its latency (intake 2a3f03c4).  Writing the
    "you're registered" outbox rows and, after commit, the newsletter-consent
    job in the request costs about ten round trips; this one intent uses
    ``INSERT ... ON CONFLICT DO NOTHING`` (one primary SQL statement).  The
    worker then queues both exactly as the request did
    (:func:`send_registration_confirmed_followups`).  The intent commits or
    rolls back with the seat, and its key makes a replay a no-op.
    """

    from community_base.events.models import EventRegistration

    from courses.services.registration_flow import insert_job_intent_once

    if registration.status != EventRegistration.Status.CONFIRMED:
        return
    registration_id = str(registration.pk)
    insert_job_intent_once(
        CONFIRMED_HANDLER,
        f"{CONFIRMED_HANDLER}:{registration_id}:{registration.version}",
        {"registration_id": registration_id, "registration_version": registration.version},
        max_attempts=5,
    )


def queue_seat_verification(registration: Any, *, send_number: int = 1) -> None:
    """Inside the seat's transaction: one durable job sends the verification email."""

    from community_base.events.models import EventRegistration

    from courses.services.registration_flow import insert_job_intent_once

    if registration.status != EventRegistration.Status.PENDING_VERIFICATION:
        return
    registration_id = str(registration.pk)
    insert_job_intent_once(
        VERIFICATION_HANDLER,
        f"{VERIFICATION_HANDLER}:{registration_id}:{registration.version}:{send_number}",
        {"registration_id": registration_id, "registration_version": registration.version},
        max_attempts=5,
    )


def send_registration_confirmed_followups(registration_id: str, version: int) -> str:
    """The confirmed seat's address, mail and newsletter consent; return a reason code.

    A seat is confirmed only by a confirmation click (its own event link, or
    another link's cascade), so the click proved the address: it is confirmed
    here, and every other event seat, course registration and sign-up still
    waiting on it with it (intake 223bd9d8).  Idempotent, and a no-op for a
    seat that a cascade confirmed (its address is already confirmed).
    """

    from community_base.events.models import EventRegistration
    from community_base.mail.service import MailConflict

    from core.page_cache import note_model_write
    from courses.services import email_verification
    from event_registrants.newsletter_contacts import queue_event_newsletter_consent

    with transaction.atomic():
        note_model_write(EventRegistration)
        registration = (
            EventRegistration.objects.select_related("event", "event__event_series", "user")
            .filter(pk=registration_id)
            .first()
        )
        if registration is None:
            return "not_found"
        email_verification.confirm_address(
            registration.normalized_email,
            method=email_verification.EmailVerification.Method.EVENT_LINK,
            exclude_seat_id=registration.pk,
        )
        if registration.version != version:
            # Cancelled or re-registered since: that version owns its own mail.
            return "registration_changed"
        try:
            send_registration_confirmed(registration)
        except MailConflict:
            # The request already queued this version's confirmation; its
            # calendar invite is rebuilt on every call, so a replay differs
            # from the stored delivery and the package refuses it.  The mail
            # exists: carry on with the newsletter consent.
            logger.info(
                "registration_confirmed_already_queued",
                extra={"event_registration_id": registration_id},
            )
        queue_event_newsletter_consent(registration)
    return "queued"


def send_seat_verification_followups(registration_id: str, version: int) -> str:
    """Send the queued seat verification email when the seat is still pending."""

    from community_base.events.models import EventRegistration
    from community_base.mail.service import MailConflict

    from core.page_cache import note_model_write
    from events.identity import canonical_detail_path
    from events.registration import send_seat_verification

    with transaction.atomic():
        note_model_write(EventRegistration)
        registration = (
            EventRegistration.objects.select_related("event", "event__event_series", "user")
            .filter(pk=registration_id)
            .first()
        )
        if registration is None:
            return "not_found"
        if (
            registration.version != version
            or registration.status != EventRegistration.Status.PENDING_VERIFICATION
        ):
            return "registration_changed"
        try:
            send_seat_verification(
                registration,
                registration.event,
                canonical_detail_path(registration.event),
                already_counted=True,
            )
        except MailConflict:
            # The delivery for this send number exists: a parallel job or the
            # request itself queued it with its own token.  The person has the
            # mail; retrying can only conflict again and ends in a dead job.
            return "already_queued"
    return "queued"


def seat_verification_job(context: Any, payload: dict) -> None:
    from community_base.jobs.runner import PermanentJobError, RetryableJobError

    del context
    registration_id = payload.get("registration_id")
    version = payload.get("registration_version")
    try:
        registration_id = str(UUID(str(registration_id)))
    except ValueError:
        raise PermanentJobError("invalid_seat_verification_payload") from None
    if not isinstance(version, int) or isinstance(version, bool):
        raise PermanentJobError("invalid_seat_verification_payload")
    try:
        send_seat_verification_followups(registration_id, version)
    except Exception as error:
        logger.warning(
            "seat_verification_followups_failed",
            extra={"event_registration_id": registration_id},
        )
        raise RetryableJobError("seat_verification_followups_failed") from error


def registration_confirmed_job(context: Any, payload: dict) -> None:
    from community_base.jobs.runner import PermanentJobError, RetryableJobError

    del context
    registration_id = payload.get("registration_id")
    version = payload.get("registration_version")
    try:
        registration_id = str(UUID(str(registration_id)))
    except ValueError:
        raise PermanentJobError("invalid_registration_confirmed_payload") from None
    if not isinstance(version, int) or isinstance(version, bool):
        raise PermanentJobError("invalid_registration_confirmed_payload")
    try:
        send_registration_confirmed_followups(registration_id, version)
    except Exception as error:
        logger.warning(
            "registration_confirmed_followups_failed",
            extra={"event_registration_id": registration_id},
        )
        raise RetryableJobError("registration_confirmed_followups_failed") from error


# --- the reminders ----------------------------------------------------------------


def _starts_in(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    if minutes % (24 * 60) == 0:
        days = minutes // (24 * 60)
        return "tomorrow" if days == 1 else f"in {days} days"
    if minutes % 60 == 0:
        hours = minutes // 60
        return "in 1 hour" if hours == 1 else f"in {hours} hours"
    return f"in {minutes} minutes"


class _DtcReminderAdapter:
    """DTC policy hooks for the shared registration-reminder planner."""

    def __init__(self, seats: Any = None) -> None:
        self._seats = seats

    def event_is_active(self, event: Any, now: datetime) -> bool:
        from events.lifecycle import PUBLISHED_STATUSES

        return event.status in PUBLISHED_STATUSES and event.effective_end_datetime > now

    def planning_events(self, now: datetime, horizon: datetime) -> Any:
        return _planning_events_queryset(now, horizon)

    def event_intervals(self, event: Any) -> dict[str, timedelta]:
        return reminder_intervals(event)

    def reminder_registrations(self, event: Any) -> Any:
        from community_base.events.models import EventRegistration

        confirmed = EventRegistration.objects.filter(
            event=event, status=EventRegistration.Status.CONFIRMED
        )
        if self._seats is not None:
            confirmed = confirmed.filter(self._seats)
        return confirmed

    def registration_eligible(self, registration: Any) -> bool:
        return True


def _precheck_db() -> str:
    """Use the local standby for read-only prechecks outside a transaction."""

    from django.db import connections

    if "replica" in settings.DATABASES and not connections["default"].in_atomic_block:
        return "replica"
    return "default"


def _planning_events_queryset(now: datetime, horizon: datetime, *, using: str | None = None) -> Any:
    from community_base.events.models import Event

    from events.lifecycle import PUBLISHED_STATUSES

    qs = Event.objects
    if using is not None:
        qs = qs.using(using)
    return qs.select_related("operator_config").filter(
        status__in=PUBLISHED_STATUSES, start_datetime__gt=now, start_datetime__lte=horizon
    )


def _due_event_intervals(
    now: datetime, horizon: datetime, *, using: str | None = None
) -> dict[int, tuple[str, datetime]]:
    """Nearest due ``(interval_label, scheduled_for)`` per upcoming event in one query."""

    due_by_event: dict[int, tuple[str, datetime]] = {}
    for event in _planning_events_queryset(now, horizon, using=using):
        due = [
            (label, delta)
            for label, delta in reminder_intervals(event).items()
            if event.start_datetime - delta <= now
        ]
        if not due:
            continue
        label, delta = min(due, key=lambda item: item[1])
        due_by_event[event.pk] = (label[:32], event.start_datetime - delta)
    return due_by_event


def _missing_due_reminders(
    due_by_event: dict[int, tuple[str, datetime]],
    *,
    seats: Any = None,
    using: str | None = None,
) -> list[Any]:
    """Unsent ``EventReminder`` rows to create across all due events (one query per interval)."""

    from community_base.events.models import EventRegistration, EventReminder
    from django.db.models import Exists, OuterRef
    from django.db.models.functions import Coalesce

    by_interval: dict[str, dict[int, datetime]] = {}
    for event_id, (label, moment) in due_by_event.items():
        by_interval.setdefault(label, {})[event_id] = moment

    to_create: list[EventReminder] = []
    for label, event_moments in by_interval.items():
        existing = EventReminder.objects.filter(
            registration_id=OuterRef("pk"),
            registration_version=OuterRef("version"),
            interval=label,
        )
        reg_manager = EventRegistration.objects
        if using is not None:
            reg_manager = reg_manager.using(using)
        qs = (
            reg_manager.filter(
                event_id__in=list(event_moments),
                status=EventRegistration.Status.CONFIRMED,
            )
            .annotate(
                _confirmed_at=Coalesce("verified_at", "created_at"),
                _has_reminder=Exists(existing),
            )
            .filter(
                _confirmed_at__lte=max(event_moments.values()),
                _has_reminder=False,
            )
            .only("id", "event_id", "version", "verified_at", "created_at", "acquisition_metadata")
        )
        if seats is not None:
            qs = qs.filter(seats)
        for registration in qs:
            moment = event_moments[registration.event_id]
            if not _website_owns_reminder(registration, moment):
                continue
            if moment < (registration.verified_at or registration.created_at):
                continue
            to_create.append(
                EventReminder(
                    registration_id=registration.pk,
                    registration_version=registration.version,
                    interval=label,
                    scheduled_for=moment,
                )
            )
    return to_create


def has_reminder_work(
    *, now: datetime | None = None, seats: Any = None, using: str | None = None
) -> bool:
    """Cheap read-only guard: any pending reminder or any due seat still missing one.

    Allows idle per-minute / 5-minute ticks inside ``POST /internal/jobs/run``
    to skip opening a primary transaction, savepoints and ``FOR UPDATE`` locks.
    """

    from community_base.events.models import EventReminder
    from community_base.events.reminder_planning import PLANNING_HORIZON

    current = now or timezone.now()
    reminders = EventReminder.objects
    if using is not None:
        reminders = reminders.using(using)
    if reminders.filter(status=EventReminder.Status.PENDING).exists():
        return True
    due_by_event = _due_event_intervals(current, current + PLANNING_HORIZON, using=using)
    if not due_by_event:
        return False
    return bool(_missing_due_reminders(due_by_event, seats=seats, using=using))


def reconcile_pending_reminders(*, now: datetime | None = None) -> tuple[int, int]:
    """Reconcile pending rows for rescheduled or cancelled events (shared policy)."""

    from community_base.events.reminder_planning import reconcile_pending_reminders as shared

    return shared(_DtcReminderAdapter(), now=now)


def plan_due_reminders(*, now: datetime | None = None, seats: Any = None) -> int:
    """Write the ``EventReminder`` rows that have come due (batched, shared policy).

    ``seats`` (a ``Q`` on ``EventRegistration``) restricts the run to those
    seats -- the default hosts' (:mod:`event_registrants.host_reminders`).
    Uses one ``select_related("operator_config")`` event read, one anti-joined
    registration read per due interval, and one ``bulk_create`` instead of
    per-event config lookups and per-registration ``get_or_create`` loops.
    """

    from community_base.events import reminder_planning
    from community_base.events.models import EventReminder

    current = now or timezone.now()
    with reminder_planning.transaction.atomic():
        reconcile_pending_reminders(now=current)
        due_by_event = _due_event_intervals(current, current + reminder_planning.PLANNING_HORIZON)
        if not due_by_event:
            return 0
        to_create = _missing_due_reminders(due_by_event, seats=seats)
        if not to_create:
            return 0
        EventReminder.objects.bulk_create(to_create, ignore_conflicts=True)
        return len(to_create)


def _claim_due_reminders_batched(*, now: datetime | None = None, limit: int = 500) -> list[str]:
    """Claim due ``EventReminder`` rows with one ``bulk_update`` instead of N saves."""

    from community_base.events.models import EventRegistration, EventReminder

    from events.lifecycle import UPCOMING, derived_status

    current = now or timezone.now()
    rows = list(
        EventReminder.objects.select_for_update(of=("self",))
        .select_related("registration__event")
        .filter(status=EventReminder.Status.PENDING, scheduled_for__lte=current)
        .order_by("scheduled_for", "id")[:limit]
    )
    if not rows:
        return []
    claimed: list[str] = []
    for reminder in rows:
        registration = reminder.registration
        event = registration.event
        stale = ""
        if registration.version != reminder.registration_version:
            stale = "registration_version_changed"
        elif registration.status != EventRegistration.Status.CONFIRMED:
            stale = "registration_inactive"
        elif derived_status(event, current) != UPCOMING:
            stale = "event_inactive"
        if stale:
            reminder.status = EventReminder.Status.SKIPPED
            reminder.reason = stale
            reminder.completed_at = current
            reminder.updated_at = current
            continue
        reminder.status = EventReminder.Status.CLAIMED
        reminder.claimed_at = current
        reminder.updated_at = current
        claimed.append(str(reminder.pk))
    EventReminder.objects.bulk_update(
        rows, ["status", "reason", "completed_at", "claimed_at", "updated_at"]
    )
    return claimed


def plan_reminders_job(context: Any, payload: dict) -> None:
    from community_base.jobs.runner import PermanentJobError

    del context
    if payload:
        raise PermanentJobError("invalid_event_reminder_plan_payload")
    now = timezone.now()
    if not has_reminder_work(now=now, using=_precheck_db()):
        return
    with transaction.atomic():
        plan_due_reminders(now=now)
        queue_claimed_reminders(_claim_due_reminders_batched(now=now, limit=500))


def queue_claimed_reminders(reminder_ids: list[str]) -> None:
    """One send job per claimed reminder; the key is the reminder's, whoever claimed it."""

    from community_base.jobs.backends import is_parallel_handler
    from community_base.jobs.dispatch import (
        DispatchError,
        _best_effort_submit,
        dispatch_after_commit,
        hash_key,
        hash_payload,
    )
    from community_base.jobs.models import JobIntent
    from community_base.jobs.registry import get_handler, validate_payload
    from community_base.kernel.conf import get
    from community_base.kernel.context import current_context
    from django.db import DEFAULT_DB_ALIAS, connections

    if not reminder_ids:
        return
    if len(reminder_ids) == 1:
        reminder_id = reminder_ids[0]
        dispatch_after_commit(
            SEND_HANDLER, f"{SEND_HANDLER}:{reminder_id}", {"reminder_id": reminder_id}
        )
        return
    if not connections[DEFAULT_DB_ALIAS].in_atomic_block:
        raise DispatchError("durable dispatch requires an active transaction")
    get_handler(SEND_HANDLER)
    due_at = timezone.now()
    correlation_id = current_context().correlation_id or ""
    candidates: dict[str, JobIntent] = {}
    for reminder_id in reminder_ids:
        key_hash = hash_key(f"{SEND_HANDLER}:{reminder_id}")
        if key_hash in candidates:
            continue
        payload = validate_payload({"reminder_id": reminder_id})
        candidates[key_hash] = JobIntent(
            handler=SEND_HANDLER,
            key_hash=key_hash,
            payload=payload,
            payload_hash=hash_payload(payload),
            max_attempts=5,
            available_at=due_at,
            correlation_id=correlation_id,
        )
    existing = set(
        JobIntent.objects.filter(key_hash__in=list(candidates)).values_list("key_hash", flat=True)
    )
    to_create = [intent for key_hash, intent in candidates.items() if key_hash not in existing]
    if not to_create:
        return
    JobIntent.objects.bulk_create(to_create, ignore_conflicts=True)
    deferred = SEND_HANDLER in get("JOBS_DEFERRED_HANDLERS") or is_parallel_handler(SEND_HANDLER)
    if not deferred:
        created_ids = [intent.id for intent in to_create]

        def _submit_all() -> None:
            for intent_id in created_ids:
                _best_effort_submit(intent_id)

        transaction.on_commit(_submit_all, using=DEFAULT_DB_ALIAS, robust=True)


def claim_due_seat_reminders(seats: Any, *, now: datetime | None = None, limit: int = 500):
    """Claim the due ``EventReminder`` rows of ``seats`` only; return their ids.

    The package's ``claim_due_reminders`` claims every due row; this is the
    same claim scoped to some seats, so planning for the default hosts can
    never send anyone else's reminder.  A reminder of a seat no longer
    confirmed, or of an event unpublished or started, is skipped.
    """

    from community_base.events.models import EventRegistration, EventReminder

    from events.lifecycle import PUBLISHED_STATUSES

    now = now or timezone.now()
    rows = list(
        EventReminder.objects.select_for_update(of=("self",))
        .select_related("registration__event")
        .filter(status=EventReminder.Status.PENDING, scheduled_for__lte=now)
        .filter(registration__in=EventRegistration.objects.filter(seats))
        .order_by("scheduled_for", "id")[:limit]
    )
    if not rows:
        return []
    claimed: list[str] = []
    for reminder in rows:
        registration = reminder.registration
        event = registration.event
        stale = ""
        if registration.version != reminder.registration_version:
            stale = "registration_version_changed"
        elif registration.status != EventRegistration.Status.CONFIRMED:
            stale = "registration_inactive"
        elif event.status not in PUBLISHED_STATUSES or event.start_datetime <= now:
            stale = "event_inactive"
        if stale:
            reminder.status = EventReminder.Status.SKIPPED
            reminder.reason = stale
            reminder.completed_at = now
            reminder.updated_at = now
            continue
        reminder.status = EventReminder.Status.CLAIMED
        reminder.claimed_at = now
        reminder.updated_at = now
        claimed.append(str(reminder.pk))
    EventReminder.objects.bulk_update(
        rows, ["status", "reason", "completed_at", "claimed_at", "updated_at"]
    )
    return claimed


def send_reminder(reminder_id: str) -> str:
    """Send one claimed reminder; return what happened as a reason code."""

    from community_base.events.models import EventRegistration, EventReminder
    from community_base.events.reminders import complete_reminder

    from course_management.package_mail import mail_idempotency_key, send_package_mail

    with transaction.atomic():
        # Lock the reminder row only: the seat's account is an outer join,
        # which PostgreSQL refuses to lock.
        reminder = (
            EventReminder.objects.select_for_update(of=("self",))
            .select_related("registration__event", "registration__user")
            .filter(pk=reminder_id)
            .first()
        )
        if reminder is None:
            return "not_found"
        if reminder.status != EventReminder.Status.CLAIMED:
            return "not_claimed"
        registration = reminder.registration
        event = registration.event
        stale = ""
        if (
            registration.version != reminder.registration_version
            or registration.status != EventRegistration.Status.CONFIRMED
        ):
            stale = "registration_inactive"
        elif not _website_owns_reminder(registration, reminder.scheduled_for):
            stale = "legacy_reminder_interval"
        elif event.start_datetime <= timezone.now():
            stale = "event_started"
        if stale:
            reminder.status = EventReminder.Status.SKIPPED
            reminder.reason = stale
            reminder.completed_at = timezone.now()
            reminder.save(update_fields=("status", "reason", "completed_at", "updated_at"))
            return stale
        delta = parse_interval(reminder.interval) or (event.start_datetime - reminder.scheduled_for)
        base_context = seat_context(registration)
        reminder_title, reminder_body = format_reminder_content(
            event.title, reminder.interval, base_context["event_when"]
        )
        delivery = send_package_mail(
            purpose=REMINDER_PURPOSE,
            to=registration.normalized_email,
            context={
                **base_context,
                "starts_in": _starts_in(delta),
                "reminder_title": reminder_title,
                "reminder_body": reminder_body,
            },
            idempotency_key=mail_idempotency_key(REMINDER_PURPOSE, str(reminder.pk)),
            category=MAIL_CATEGORY,
            user=registration.user,
            **mail_sender_kwargs(event),
        )
        complete_reminder(reminder.pk, delivery)
    return "sent"


def send_reminder_job(context: Any, payload: dict) -> None:
    from community_base.events.reminders import fail_reminder
    from community_base.jobs.runner import PermanentJobError

    del context
    reminder_id = payload.get("reminder_id")
    if not isinstance(reminder_id, str) or not reminder_id:
        raise PermanentJobError("invalid_event_reminder_payload")
    try:
        send_reminder(reminder_id)
    except Exception as error:
        # The claim must not stay CLAIMED forever; record a safe code only.
        with contextlib.suppress(Exception):
            fail_reminder(reminder_id, reason="event_reminder_send_failed")
        raise PermanentJobError("event_reminder_send_failed") from error


def register_jobs() -> None:
    """Register attendee-mail handlers and the five-minute schedule (app ready)."""

    from community_base.jobs import registry

    registry.register_handler(PLAN_HANDLER)(plan_reminders_job)
    registry.register_handler(SEND_HANDLER)(send_reminder_job)
    registry.register_handler(CONFIRMED_HANDLER)(registration_confirmed_job)
    registry.register_handler(VERIFICATION_HANDLER)(seat_verification_job)
    registry.register_handler(STREAM_CALENDAR_HANDLER)(stream_calendar_update_job)
    registry.schedule(
        PLAN_HANDLER, "*/5 * * * *", {}, name="event_registrants.plan_reminders.every_5_minutes"
    )
    # The package schedule is replaced, not doubled: both would claim the
    # same EventReminder rows.  Its handler stays registered (harmless).
    registry._schedules.pop(PACKAGE_REMINDER_SCHEDULE, None)
