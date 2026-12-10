"""Give default hosts a seat at the already upcoming events; retire host-only sends.

From now on a default host is a normal attendee
(``event_registrants.host_reminders``): a seat at each published upcoming
event, with the normal confirmation when the event is published and the
normal reminders after.  For events that were already upcoming, publication
has passed, so the seat is written here without a confirmation -- the worker
would otherwise mail one per event at once -- and reminders whose moment came
before the seat are never replayed.  A host who already holds a seat (any
state, by account or address) keeps it.

The host-only reminder jobs queued by 0021's planner are superseded by the
seat's reminders; they are closed here so none of them is sent too.
"""

from django.db import migrations
from django.db.models import Q
from django.utils import timezone

SEAT_SOURCE = "default-event-host"
RETIRED_HANDLER = "event_registrants.send_host_reminder"
PUBLISHED_STATUSES = ("upcoming", "completed")


def forwards(apps, schema_editor):
    alias = schema_editor.connection.alias
    DefaultEventHost = apps.get_model("event_registrants", "DefaultEventHost")
    EventRegistrationMeta = apps.get_model("event_registrants", "EventRegistrationMeta")
    Event = apps.get_model("events", "Event")
    EventRegistration = apps.get_model("events", "EventRegistration")
    JobIntent = apps.get_model("cb_jobs", "JobIntent")

    now = timezone.now()
    JobIntent.objects.using(alias).filter(
        handler=RETIRED_HANDLER, status__in=("pending", "submitted", "failed")
    ).update(status="dead", last_error="superseded_by_host_seat", updated_at=now)

    hosts = DefaultEventHost.objects.using(alias).select_related("email_address__user")
    upcoming = list(
        Event.objects.using(alias).filter(status__in=PUBLISHED_STATUSES, start_datetime__gt=now)
    )
    for default in hosts.filter(
        host__is_active=True, email_address__verified=True, email_address__user__is_active=True
    ):
        address = default.email_address
        user = address.user
        email = address.email.strip()
        if not email:
            continue
        name = f"{user.first_name} {user.last_name}".strip() or user.username or ""
        for event in upcoming:
            held = (
                EventRegistration.objects.using(alias)
                .filter(event=event)
                .filter(Q(user_id=user.pk) | Q(normalized_email=email.lower()))
                .exists()
            )
            if held:
                continue
            seat = EventRegistration.objects.using(alias).create(
                event=event,
                user=user,
                original_email=email,
                normalized_email=email.lower(),
                display_name=name[:200],
                status="confirmed",
                verified_at=now,
                acquisition_metadata={"source": SEAT_SOURCE},
            )
            EventRegistrationMeta.objects.using(alias).create(registration=seat)


class Migration(migrations.Migration):
    dependencies = [
        ("event_registrants", "0021_defaulteventhost"),
        ("cb_jobs", "0002_jobintent_cb_jobs_external_id_unique"),
        ("accounts", "0016_course_interest_signup"),
    ]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
