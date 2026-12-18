"""Read-only view of the pre-start Slack announcement: armed rows and bot access."""

from __future__ import annotations

import json
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from event_livestream import announce, slack
from event_livestream.models import EventLivestream


class Command(BaseCommand):
    help = "Read which prepared broadcasts will be announced shortly before they start."

    def add_arguments(self, parser):
        parser.add_argument("action", choices=("inventory", "access"))
        parser.add_argument("--hours", type=float, default=36.0)

    def handle(self, *args, **options):
        if options["action"] == "access":
            return self.access()
        return self.inventory(options["hours"])

    def access(self):
        if not slack.configured():
            raise CommandError("The livestream Dapier connection is not configured.")
        try:
            return json.dumps(slack.access_check(announce.channel()), indent=2)
        except slack.SlackError as error:
            raise CommandError(f"Slack access check failed: {error.code}") from None

    def inventory(self, hours: float):
        now = timezone.now()
        rows = (
            EventLivestream.objects.filter(
                event__start_datetime__gte=now - timedelta(hours=hours),
                event__start_datetime__lte=now + timedelta(hours=hours),
            )
            .select_related("event")
            .order_by("event__start_datetime")
        )
        report = {
            "environment": getattr(settings, "ENVIRONMENT", ""),
            "enabled": announce.enabled(),
            "channel": announce.channel() if announce.enabled() else None,
            "rows": [
                {
                    "event": row.event.public_id,
                    "slug": row.event.slug,
                    "title": row.event.title,
                    "starts_at": row.event.start_datetime,
                    "event_status": row.event.status,
                    "mode": row.mode,
                    "state": row.state,
                    **announce.status(row),
                }
                for row in rows
            ],
        }
        return json.dumps(report, indent=2, default=str)
