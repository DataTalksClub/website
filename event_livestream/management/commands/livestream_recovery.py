"""Read the provider state for prepared DTC broadcasts."""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from event_livestream import dapier, recovery
from event_livestream.models import EventLivestream
from event_livestream.services import _row_for_event_ref, event_ref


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
    help = "Read the inventory of prepared DTC broadcasts."

    def add_arguments(self, parser):
        parser.add_argument("action", choices=("inventory",))
        parser.add_argument("event", nargs="?")

    def handle(self, *args, **options):
        event = options["event"]
        if not event:
            return self.inventory()
        row = _row_for_event_ref(event)
        if row is None:
            raise CommandError("No livestream row for this event.")
        return json.dumps(self.inspect(row), default=str)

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
