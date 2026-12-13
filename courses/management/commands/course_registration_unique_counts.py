"""Deduped course-registration headcount for the whole site.

    uv run --frozen python manage.py course_registration_unique_counts
    uv run --frozen python manage.py course_registration_unique_counts --family de-zoomcamp

Read-only; output is aggregate counts only (rows plus distinct normalized
emails per cohort, per family, and globally) -- never emails or learner
identities.  Exists so the "how many people ever registered" number behind
the speaker-page students strip is one reproducible command rather than a
hand-written query.
"""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand
from django.utils import timezone

from courses.services.registration_totals_admin import course_registration_totals


class Command(BaseCommand):
    help = (
        "Read-only report of course registration rows and distinct "
        "emails per cohort, per family, and globally. Prints no identities."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--family",
            default="",
            help="Optional course family slug to scope the report to.",
        )

    def handle(self, *args, **options) -> None:
        payload: dict[str, str] = {}
        if options["family"]:
            payload["family"] = options["family"]
        report = course_registration_totals(payload)
        report["counted_at_utc"] = timezone.now().isoformat()
        self.stdout.write(json.dumps(report, indent=2, sort_keys=True))
