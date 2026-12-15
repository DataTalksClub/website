"""Inspect upcoming broadcasts, adopt one, or request intentional finish."""

from __future__ import annotations

import json
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from event_livestream import dapier, recovery
from event_livestream.models import EventLivestream
from event_livestream.services import _row_for_event_ref, event_ref
from events.lifecycle import is_published

ADOPTION_LEAD = timedelta(minutes=15)


def _identity(row):
    return {
        "event": row.event.public_id,
        "starts_at": row.event.start_datetime,
        "broadcast_id": row.broadcast_id,
        "stream_id": row.stream_id,
        "watch_url": row.watch_url,
        "thumbnail_set": row.thumbnail_broadcast_id == row.broadcast_id
        and bool(row.thumbnail_sha256),
        **recovery.status(row),
    }


class Command(BaseCommand):
    help = "Inventory or adopt an upcoming livestream, or request intentional finish."

    def add_arguments(self, parser):
        parser.add_argument("action", choices=("inventory", "enable", "finish"))
        parser.add_argument("event", nargs="?")

    def handle(self, *args, **options):
        action, event = options["action"], options["event"]
        if action == "inventory" and not event:
            return self.inventory()
        if not event:
            raise CommandError("Supply the event ID.")
        try:
            with transaction.atomic():
                row = _row_for_event_ref(event)
                if row is None:
                    raise CommandError("No livestream row for this event.")
                row = EventLivestream.objects.select_for_update().get(pk=row.pk)
                if action == "enable":
                    result = self.enable(row)
                elif action == "finish":
                    if not row.managed_recovery:
                        raise CommandError("This event has no managed broadcast.")
                    if row.state != EventLivestream.State.FINISHED:
                        recovery.request_finish(row, timezone.now())
                    result = _identity(row)
                else:
                    result = self.inspect(row)
        except dapier.DapierError as error:
            raise CommandError(error.code) from None
        return json.dumps(result, default=str)

    def inspect(self, row):
        result = _identity(row)
        if row.broadcast_id:
            try:
                observation = dapier.call(
                    "check", recovery.provider_payload(row, event_ref(row.event))
                )
            except dapier.DapierError as error:
                result["provider_error"] = error.code
            else:
                result["provider"] = observation
        return result

    def inventory(self):
        rows = (
            EventLivestream.objects.filter(event__start_datetime__gt=timezone.now())
            .exclude(broadcast_id="")
            .select_related("event")
            .order_by("event__start_datetime")
        )
        return json.dumps([self.inspect(row) for row in rows], default=str)

    def enable(self, row):
        if (
            row.mode != EventLivestream.Mode.AUTO
            or row.state != EventLivestream.State.PREPARED
            or row.started_at
            or row.live_at
            or row.finish_requested_at
            or not is_published(row.event)
            or not all((row.broadcast_id, row.stream_id, row.zoom_meeting_id))
            or row.event.start_datetime <= timezone.now() + ADOPTION_LEAD
        ):
            raise CommandError(
                "Select a prepared, published automatic event more than 15 minutes away."
            )
        result = dapier.call(
            "enable-recovery", recovery.provider_payload(row, event_ref(row.event))
        )
        if result.get("managed_recovery") is not True:
            raise CommandError("Provider did not confirm the managed stream settings.")
        row.managed_recovery = True
        row.save(update_fields=("managed_recovery", "updated_at"))
        return {**_identity(row), "provider": result}
