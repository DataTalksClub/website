"""Schedule private reminders for the site's configured event hosts."""

from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from community_base.events.models import Event, EventHost
from community_base.jobs import registry
from community_base.jobs.dispatch import dispatch_after_commit
from community_base.jobs.runner import PermanentJobError
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from course_management.package_mail import mail_idempotency_key, send_package_mail
from event_registrants.models import DefaultEventHost
from event_registrants.registrant_mail import (
    DEFAULT_TIMEZONE,
    MAIL_CATEGORY,
    REMINDER_PURPOSE,
    _starts_in,
    event_page_url,
    event_when,
    google_calendar_url,
    reminder_intervals,
)
from event_registrants.sender import mail_sender_kwargs
from events.lifecycle import PUBLISHED_STATUSES
from events.publication import completeness_gaps

PLAN_HANDLER = "event_registrants.plan_host_reminders"
SEND_HANDLER = "event_registrants.send_host_reminder"
SCHEDULE_NAME = "event_registrants.plan_host_reminders.every_minute"
DELIVERY_WINDOW = timedelta(minutes=5)


def plan_host_reminders(*, event_id: int | None = None) -> int:
    """Assign hosts and queue future intervals, optionally for one event."""
    hosts = list(DefaultEventHost.objects.using("default").filter(host__is_active=True))
    if not hosts:
        return 0
    upcoming = Event.objects.using("default").filter(
        status__in=PUBLISHED_STATUSES, start_datetime__gt=timezone.now()
    )
    if event_id is not None:
        upcoming = upcoming.filter(pk=event_id)
    queued = 0
    for pk in upcoming.values_list("pk", flat=True):
        with transaction.atomic():
            event = upcoming.select_for_update().filter(pk=pk).first()
            if event is None or completeness_gaps(event):
                continue
            now = timezone.now()
            intervals = reminder_intervals(event)
            for default in hosts:
                _ensure_host_link(event, default.host_id)
                for interval, delta in intervals.items():
                    due_at = event.start_datetime - delta
                    if due_at <= now:
                        continue
                    payload = {
                        "event_id": event.pk,
                        "default_host_id": default.pk,
                        "interval": interval,
                        "due_at": due_at.isoformat(),
                    }
                    key = mail_idempotency_key(
                        SEND_HANDLER, str(event.pk), str(default.pk), interval, due_at.isoformat()
                    )
                    _, created = dispatch_after_commit(
                        SEND_HANDLER, key, payload, available_at=due_at
                    )
                    queued += int(created)
    return queued


def _ensure_host_link(event: Event, host_id: int) -> None:
    links = event.event_host_links
    if links.filter(host_id=host_id, role="host").exists():
        return
    last = links.aggregate(last=Max("position"))["last"]
    EventHost.objects.create(
        event=event, host_id=host_id, role="host", position=0 if last is None else last + 1
    )


def plan_host_reminders_job(context: Any, payload: dict) -> None:
    if payload:
        raise PermanentJobError("invalid_host_reminder_plan_payload")
    plan_host_reminders()


def send_host_reminder_job(context: Any, payload: dict) -> None:
    try:
        event_id = int(payload["event_id"])
        default_host_id = int(payload["default_host_id"])
        interval = str(payload["interval"])
        due_at = datetime.fromisoformat(payload["due_at"])
        if timezone.is_naive(due_at):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise PermanentJobError("invalid_host_reminder_payload") from None

    with transaction.atomic():
        now = timezone.now()
        if not due_at <= now < due_at + DELIVERY_WINDOW:
            return
        event = (
            Event.objects.select_for_update()
            .filter(pk=event_id, status__in=PUBLISHED_STATUSES, start_datetime__gt=now)
            .first()
        )
        if event is None:
            return
        delta = reminder_intervals(event).get(interval)
        if delta is None or event.start_datetime - delta != due_at:
            return
        default = (
            DefaultEventHost.objects.select_related("email_address__user")
            .filter(
                pk=default_host_id,
                host__is_active=True,
                email_address__verified=True,
                email_address__user__is_active=True,
            )
            .first()
        )
        if (
            default is None
            or not event.event_host_links.filter(host_id=default.host_id, role="host").exists()
        ):
            return
        address = default.email_address
        page_url = event_page_url(event)
        send_package_mail(
            purpose=REMINDER_PURPOSE,
            to=address.email,
            context={
                "event_title": event.title,
                "event_when": event_when(event, ZoneInfo(DEFAULT_TIMEZONE)),
                "event_url": page_url,
                "calendar_url": google_calendar_url(event, page_url=page_url, join_url=""),
                "starts_in": _starts_in(delta),
            },
            idempotency_key=mail_idempotency_key(
                REMINDER_PURPOSE,
                "host",
                str(event.pk),
                str(default.pk),
                interval,
                due_at.isoformat(),
            ),
            category=MAIL_CATEGORY,
            user=address.user,
            **mail_sender_kwargs(event),
        )


def register_jobs() -> None:
    registry.register_handler(PLAN_HANDLER)(plan_host_reminders_job)
    registry.register_handler(SEND_HANDLER)(send_host_reminder_job)
    registry.schedule(PLAN_HANDLER, "* * * * *", {}, name=SCHEDULE_NAME)
