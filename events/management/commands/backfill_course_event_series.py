"""Idempotent backfill linking confidently identified course events to EventSeries."""

from __future__ import annotations

from collections import defaultdict

from community_base.events.models import Event
from community_base.events.series_sync import reconcile_package_cohort_events
from django.core.management.base import BaseCommand
from django.db import transaction

from courses.models import Cohort
from event_registrants.models import CohortSignupEvents, EventCohort


def backfill_course_event_series(*, dry_run: bool = False, cohort_ref: str = "") -> dict[str, int]:
    """Discover cohort-linked events from EventCohort and CohortSignupEvents and link to EventSeries."""
    events_by_cohort: dict[int, dict[int, Event]] = defaultdict(dict)

    event_cohorts = EventCohort.objects.select_related("event", "cohort__course")
    signup_links = CohortSignupEvents.objects.select_related(
        "cohort__course", "kickoff_event", "event_series"
    )
    if cohort_ref:
        course_slug, _, identifier = cohort_ref.strip("/").partition("/")
        if course_slug and identifier:
            event_cohorts = event_cohorts.filter(
                cohort__course__slug=course_slug, cohort__identifier=identifier
            )
            signup_links = signup_links.filter(
                cohort__course__slug=course_slug, cohort__identifier=identifier
            )

    for link in event_cohorts:
        events_by_cohort[link.cohort_id][link.event_id] = link.event

    signup_by_cohort: dict[int, CohortSignupEvents] = {}
    for s_link in signup_links:
        signup_by_cohort[s_link.cohort_id] = s_link
        if s_link.kickoff_event_id and s_link.kickoff_event is not None:
            events_by_cohort[s_link.cohort_id][s_link.kickoff_event_id] = s_link.kickoff_event

    totals = {
        "cohorts_processed": 0,
        "series_created": 0,
        "events_linked": 0,
        "events_unchanged": 0,
        "events_skipped_unrelated": 0,
    }

    cohorts = {
        c.pk: c
        for c in Cohort.objects.select_related("course").filter(pk__in=events_by_cohort.keys())
    }
    for cohort_id in sorted(events_by_cohort):
        cohort = cohorts.get(cohort_id)
        if cohort is None:
            continue
        cohort_events = list(events_by_cohort[cohort_id].values())
        if not cohort_events:
            continue
        signup = signup_by_cohort.get(cohort_id)
        existing_series = signup.event_series if signup else None
        series_name = f"{cohort.course.title} ({cohort.identifier})"
        series_slug = f"{cohort.course.slug}-{cohort.identifier}"

        with transaction.atomic():
            report = reconcile_package_cohort_events(
                events=cohort_events,
                series_name=series_name,
                series_slug=series_slug,
                existing_series=existing_series,
                dry_run=dry_run,
            )
            if not dry_run and report.series_id is not None:
                if signup is None:
                    CohortSignupEvents.objects.create(
                        cohort=cohort, event_series_id=report.series_id
                    )
                elif signup.event_series_id is None:
                    CohortSignupEvents.objects.filter(
                        pk=signup.pk, event_series__isnull=True
                    ).update(event_series_id=report.series_id)

        totals["cohorts_processed"] += 1
        totals["series_created"] += int(report.series_created)
        totals["events_linked"] += report.linked_count
        totals["events_unchanged"] += report.unchanged_count
        totals["events_skipped_unrelated"] += report.skipped_unrelated_count

    return totals


class Command(BaseCommand):
    help = "Backfill EventSeries links for confidently identified course-related events."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Report without writing.")
        parser.add_argument(
            "--cohort",
            default="",
            help="Optional cohort ref <course-slug>/<identifier> to scope backfill.",
        )

    def handle(self, *args, **options):
        del args
        dry_run = bool(options["dry_run"])
        cohort_ref = str(options["cohort"] or "").strip()
        totals = backfill_course_event_series(dry_run=dry_run, cohort_ref=cohort_ref)
        prefix = "[dry-run] " if dry_run else ""
        self.stdout.write(
            f"{prefix}cohorts={totals['cohorts_processed']} "
            f"series_created={totals['series_created']} "
            f"linked={totals['events_linked']} "
            f"unchanged={totals['events_unchanged']} "
            f"skipped_unrelated={totals['events_skipped_unrelated']}"
        )
