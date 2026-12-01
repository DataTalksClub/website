"""Revision-fenced handlers, registered on the existing durable scheduler."""

from community_base.jobs.registry import register_handler
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from courses.models import Announcement
from courses.services.launch_announcements import approved_targets, validate_anchor
from courses.services.launch_fanout import dispatch_fanout
from courses.services.launch_transport import (
    submit_email,
    submit_telegram,
    telegram_destination_reference,
)
from courses.services.launch_validation import LaunchError, live_cohort, serialize_rows


@register_handler("courses.announcement")
def dispatch_announcement(context, payload):
    del context
    with transaction.atomic():
        rows = Announcement.objects.filter(pk=payload.get("announcement_id"))
        serialize_rows(rows)
        row = rows.first()
        if row is None or row.revision != payload.get("revision"):
            return
        if row.status == "dispatching":
            row.status = "ambiguous"
            row.reason_code = "interrupted_dispatch"
            row.save(update_fields=["status", "reason_code"])
            return
        if not is_due(row):
            return
        if not validate_current(row):
            return
        targets = None
        if row.channel == "fanout":
            try:
                targets = approved_targets(row)
            except LaunchError:
                row.status = "draft"
                row.approved_revision = None
                row.reason_code = "destination_changed"
                row.save(update_fields=["status", "approved_revision", "reason_code"])
                return
        if row.channel == "telegram":
            row._telegram_destination_key = telegram_destination_reference(row)
        row.status = "dispatching"
        row.save(update_fields=["status"])
    status = "submitted"
    if row.channel == "email":
        submit_email(row)
    elif row.channel == "fanout":
        status = dispatch_fanout(row, targets)
    else:
        status = submit_telegram(row)
    Announcement.objects.filter(pk=row.pk, revision=row.revision).filter(
        Q(status="dispatching") | Q(status="ambiguous", reason_code="interrupted_dispatch")
    ).update(status=status, reason_code="")


def validate_current(row):
    try:
        live_cohort(row.cohort)
        validate_anchor(row)
    except LaunchError:
        row.status = "draft"
        row.reason_code = "start_or_delivery_changed"
        row.approved_revision = None
        row.save(update_fields=["status", "reason_code", "approved_revision"])
        return False
    return True


def is_due(row):
    return (
        row.status == "scheduled"
        and (row.channel != "fanout" or row.approved_revision == row.revision)
        and row.scheduled_at is not None
        and row.scheduled_at <= timezone.now()
    )
