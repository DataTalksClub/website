"""Idempotently create the Modern Data Engineering event series and attach its sessions."""

from __future__ import annotations

import json

from community_base.events.models import VISIBILITY_PUBLIC, Event, EventSeries
from community_base.events.services import attach_event_to_series
from django.core.management.base import BaseCommand
from django.db import transaction

SERIES_SLUG = "modern-data-engineering"
SERIES_NAME = "Modern Data Engineering: Free Live Sessions"
SERIES_DESCRIPTION = (
    "Six free live sessions by Alexey Grigorev on what data engineers do, what employers "
    "ask for in 2027, SQL and system design interviews, take-home assignments, forward "
    "deployed engineering, and building a data engineering portfolio project."
)

# Ordered sessions from /blog/modern-data-engineering.html: (position, public_id, slug)
MDE_SESSIONS: tuple[tuple[int, int, str], ...] = (
    (1, 481, "what-does-a-data-engineer-do"),
    (2, 483, "data-engineering-job-market-and-skills-in-2027"),
    (3, 482, "sql-and-system-design-for-data-engineering-interviews"),
    (4, 479, "a-data-engineering-take-home-assignment-worked-through"),
    (5, 477, "forward-deployed-engineering-in-data"),
    (6, 480, "build-a-data-engineering-portfolio-project"),
)


class Command(BaseCommand):
    help = (
        "Idempotently create/update the Modern Data Engineering EventSeries "
        "and attach its sessions."
    )

    def handle(self, *args, **options) -> None:
        with transaction.atomic():
            series, created = EventSeries.objects.update_or_create(
                slug=SERIES_SLUG,
                defaults={
                    "name": SERIES_NAME,
                    "description": SERIES_DESCRIPTION,
                    "cadence": "none",
                    "day_of_week": None,
                    "start_time": None,
                    "timezone": "Europe/Berlin",
                    "is_active": True,
                    "visibility": VISIBILITY_PUBLIC,
                },
            )
            attached: list[dict[str, object]] = []
            missing: list[dict[str, object]] = []
            for position, public_id, slug in MDE_SESSIONS:
                event = (
                    Event.objects.filter(public_id=public_id).first()
                    or Event.objects.filter(slug=slug).first()
                )
                if event is None:
                    missing.append({"position": position, "public_id": public_id, "slug": slug})
                    continue
                attach_event_to_series(event, series)
                if event.series_position != position:
                    event.series_position = position
                    event.save(update_fields=["series_position", "updated_at"])
                attached.append(
                    {
                        "position": position,
                        "id": str(event.content_id) if event.content_id else None,
                        "pk": event.pk,
                        "public_id": event.public_id,
                        "slug": event.slug,
                        "title": event.title,
                    }
                )

        self.stdout.write(
            json.dumps(
                {
                    "series_id": series.pk,
                    "slug": series.slug,
                    "created": created,
                    "attached_count": len(attached),
                    "attached": attached,
                    "missing": missing,
                },
                indent=2,
            )
        )
