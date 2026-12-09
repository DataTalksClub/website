"""Idempotent backfill linking confidently identified course events to EventSeries."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import timedelta
from typing import Any
from uuid import UUID

from community_base.events.models import Event
from community_base.events.series_sync import (
    SeriesReconcileReport,
    reconcile_package_cohort_events,
)
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction

from courses.models import Cohort, Course, RegistrationCampaign
from event_registrants.models import CohortSignupEvents, EventCohort
from events.publication import completeness_gaps

_COURSE_COHORT_URL_RE = re.compile(r"/courses/([a-z0-9-]+)/([a-z0-9-]+)(?:/|$|[\"'?#])", re.I)
_COURSE_URL_RE = re.compile(r"/courses/([a-z0-9-]+)(?:/|$|[\"'?#])", re.I)
_CAMPAIGN_URL_RE = re.compile(r"/register/([a-z0-9-]+)(?:/|$|[\"'?#])", re.I)


def _event_search_blob(event: Event) -> str:
    materials = ""
    if event.materials:
        try:
            materials = json.dumps(event.materials)
        except TypeError:
            materials = str(event.materials)
    return "\n".join(
        [
            event.title or "",
            event.slug or "",
            event.description or "",
            event.description_html or "",
            materials,
        ]
    )


def _course_aliases(course: Course) -> tuple[str, ...]:
    slug = (course.slug or "").lower()
    title = (course.title or "").lower()
    aliases: list[str] = []
    if title:
        aliases.append(title)
    if slug:
        aliases.append(slug)
        aliases.append(slug.replace("-", " "))
    if "generative-media" in slug or "generative media" in title or "production ai agents" in title:
        aliases.extend(["mediagen", "generative media", "production ai agents"])
    if (
        "data-engineering-zoomcamp" in slug
        or "de-zoomcamp" in slug
        or "data engineering zoomcamp" in title
    ):
        aliases.extend(["data engineering zoomcamp", "de zoomcamp", "de-zoomcamp"])
    if (
        "ml-zoomcamp" in slug
        or "machine-learning-zoomcamp" in slug
        or "machine learning zoomcamp" in title
    ):
        aliases.extend(["ml zoomcamp", "ml-zoomcamp", "machine learning zoomcamp"])
    if "mlops-zoomcamp" in slug or "mlops zoomcamp" in title:
        aliases.extend(["mlops zoomcamp", "mlops-zoomcamp"])
    if "llm-zoomcamp" in slug or "llm zoomcamp" in title:
        aliases.extend(["llm zoomcamp", "llm-zoomcamp"])
    if "ai-dev-tools-zoomcamp" in slug or "ai dev tools zoomcamp" in title:
        aliases.extend(["ai dev tools zoomcamp", "ai-dev-tools-zoomcamp"])
    return tuple(dict.fromkeys(a for a in aliases if a))


def _is_retired(event: Event) -> bool:
    """Archived rows and rows titled as superseded never join a course by content.

    A superseded duplicate (for example an archived draft titled "SUPERSEDED
    by event 475") names the course like the real event does; only an explicit
    EventCohort link could still attach it.
    """

    return event.status == "archived" or "superseded" in (event.title or "").lower()


def _discover_cohort_for_event(
    event: Event,
    *,
    courses_by_slug: dict[str, Course],
    cohorts_by_key: dict[tuple[str, str], Cohort],
    cohorts_by_course: dict[UUID, list[Cohort]],
    campaigns_by_slug: dict[str, RegistrationCampaign],
    course_aliases: dict[UUID, tuple[str, ...]],
) -> tuple[Cohort | None, str]:
    """Return (cohort, status) where status is 'matched', 'ambiguous', or 'unmatched'."""
    blob = _event_search_blob(event)
    lower_title_slug = f"{event.title or ''} {event.slug or ''}".lower()

    # 1. Explicit /courses/<course>/<identifier> link
    explicit_cohorts: set[int] = set()
    for c_slug, ident in _COURSE_COHORT_URL_RE.findall(blob):
        cohort = cohorts_by_key.get((c_slug.lower(), ident.lower()))
        if cohort is not None:
            explicit_cohorts.add(cohort.pk)
    if len(explicit_cohorts) == 1:
        cid = next(iter(explicit_cohorts))
        for cohort_list in cohorts_by_course.values():
            for c in cohort_list:
                if c.pk == cid:
                    return c, "matched"
    if len(explicit_cohorts) > 1:
        return None, "ambiguous"

    # 2. Match Course via URL, campaign URL, or title/slug aliases
    matched_course_ids: set[UUID] = set()
    for c_slug in _COURSE_URL_RE.findall(blob):
        course = courses_by_slug.get(c_slug.lower())
        if course is not None:
            matched_course_ids.add(course.pk)
    campaign_cohort_hints: set[int] = set()
    for camp_slug in _CAMPAIGN_URL_RE.findall(blob):
        camp = campaigns_by_slug.get(camp_slug.lower())
        current = camp.current_course if camp is not None else None
        if current is not None:
            matched_course_ids.add(current.course_id)
            campaign_cohort_hints.add(current.pk)
    for course_id, aliases in course_aliases.items():
        if any(alias in lower_title_slug for alias in aliases):
            matched_course_ids.add(course_id)

    if not matched_course_ids:
        return None, "unmatched"
    if len(matched_course_ids) > 1:
        return None, "ambiguous"

    course_id = next(iter(matched_course_ids))
    candidates = cohorts_by_course.get(course_id, [])
    if not candidates:
        return None, "unmatched"
    if len(candidates) == 1:
        return candidates[0], "matched"

    # 3. Disambiguate Cohort by explicit identifier/year in title/slug
    id_matches = [
        c
        for c in candidates
        if re.search(
            rf"(?<![a-z0-9]){re.escape(c.identifier.lower())}(?![a-z0-9])",
            lower_title_slug,
        )
        or (c.year and re.search(rf"(?<!\d){c.year}(?!\d)", lower_title_slug))
    ]
    if len(id_matches) == 1:
        return id_matches[0], "matched"
    if len(id_matches) > 1:
        return None, "ambiguous"

    # 4. Disambiguate by date window around cohort start/end
    if event.start_datetime is not None:
        ev_date = event.start_datetime.date()
        window_matches = [
            c
            for c in candidates
            if c.start_date is not None
            and (c.start_date - timedelta(days=60))
            <= ev_date
            <= ((c.end_date or c.start_date) + timedelta(days=30))
        ]
        if len(window_matches) == 1:
            return window_matches[0], "matched"

        year_matches = [c for c in candidates if c.year == ev_date.year]
        if len(year_matches) == 1:
            return year_matches[0], "matched"

    if len(campaign_cohort_hints) == 1:
        hint_id = next(iter(campaign_cohort_hints))
        for c in candidates:
            if c.pk == hint_id:
                return c, "matched"

    return None, "ambiguous"


def backfill_course_event_series(
    *,
    dry_run: bool = False,
    cohort_ref: str = "",
    incomplete_out: list[dict[str, object]] | None = None,
) -> dict[str, int]:
    """Discover cohort-linked events from EventCohort, CohortSignupEvents, and event metadata.

    Only complete events (a type, a speaker and a description, the rule the
    PostgreSQL ``dtc_event_complete`` constraint trigger enforces at commit)
    are linked.  An incomplete legacy event would make the whole cohort's
    transaction fail at COMMIT, so it is set aside and reported -- in the dry
    run too, so the dry run predicts what PostgreSQL will accept -- for an
    operator to complete or archive first.  Each cohort commits on its own, so
    a replay after a partial run links only what is still missing.
    """
    events_by_cohort: dict[int, dict[int, Event]] = defaultdict(dict)
    explicit_event_ids: set[int] = set()

    event_cohorts = EventCohort.objects.select_related("event", "cohort__course")
    signup_links = CohortSignupEvents.objects.select_related(
        "cohort__course", "kickoff_event", "event_series"
    )
    scoped_course_slug = ""
    scoped_identifier = ""
    if cohort_ref:
        scoped_course_slug, _, scoped_identifier = cohort_ref.strip("/").partition("/")
        if scoped_course_slug and scoped_identifier:
            event_cohorts = event_cohorts.filter(
                cohort__course__slug=scoped_course_slug, cohort__identifier=scoped_identifier
            )
            signup_links = signup_links.filter(
                cohort__course__slug=scoped_course_slug, cohort__identifier=scoped_identifier
            )

    for link in event_cohorts:
        events_by_cohort[link.cohort_id][link.event_id] = link.event
        explicit_event_ids.add(link.event_id)

    signup_by_cohort: dict[int, CohortSignupEvents] = {}
    for s_link in signup_links:
        signup_by_cohort[s_link.cohort_id] = s_link
        if s_link.kickoff_event_id and s_link.kickoff_event is not None:
            events_by_cohort[s_link.cohort_id][s_link.kickoff_event_id] = s_link.kickoff_event
            explicit_event_ids.add(s_link.kickoff_event_id)

    # Discover unlinked course events beyond preexisting EventCohort/CohortSignupEvents rows.
    all_courses = list(Course.objects.all())
    all_cohorts = list(Cohort.objects.select_related("course").all())
    courses_by_slug = {c.slug.lower(): c for c in all_courses if c.slug}
    cohorts_by_key = {(c.course.slug.lower(), c.identifier.lower()): c for c in all_cohorts}
    cohorts_by_course: dict[UUID, list[Cohort]] = defaultdict(list)
    for c in all_cohorts:
        cohorts_by_course[c.course_id].append(c)
    campaigns_by_slug = {
        camp.slug.lower(): camp
        for camp in RegistrationCampaign.objects.select_related("current_course").all()
        if camp.slug
    }
    course_aliases = {c.pk: _course_aliases(c) for c in all_courses}

    discovered_from_content = 0
    events_ambiguous = 0
    unlinked_events = Event.objects.filter(event_series__isnull=True).exclude(
        pk__in=explicit_event_ids
    )
    for event in unlinked_events:
        if _is_retired(event):
            continue
        cohort, match_status = _discover_cohort_for_event(
            event,
            courses_by_slug=courses_by_slug,
            cohorts_by_key=cohorts_by_key,
            cohorts_by_course=cohorts_by_course,
            campaigns_by_slug=campaigns_by_slug,
            course_aliases=course_aliases,
        )
        if match_status == "ambiguous":
            events_ambiguous += 1
            continue
        if cohort is None:
            continue
        if scoped_course_slug and scoped_identifier:
            if cohort.course.slug != scoped_course_slug or cohort.identifier != scoped_identifier:
                continue
        events_by_cohort[cohort.pk][event.pk] = event
        discovered_from_content += 1

    totals = {
        "cohorts_processed": 0,
        "series_created": 0,
        "events_linked": 0,
        "events_unchanged": 0,
        "events_skipped_unrelated": 0,
        "discovered_from_content": discovered_from_content,
        "events_ambiguous": events_ambiguous,
        "events_incomplete_skipped": 0,
        "cohorts_failed": 0,
    }

    cohorts = {
        c.pk: c
        for c in Cohort.objects.select_related("course").filter(pk__in=events_by_cohort.keys())
    }
    for cohort_id in sorted(events_by_cohort):
        cohort = cohorts.get(cohort_id)
        if cohort is None:
            continue
        cohort_events = []
        for event in events_by_cohort[cohort_id].values():
            gaps = completeness_gaps(event)
            if gaps:
                totals["events_incomplete_skipped"] += 1
                if incomplete_out is not None:
                    incomplete_out.append(
                        {
                            "cohort": f"{cohort.course.slug}/{cohort.identifier}",
                            "event_pk": event.pk,
                            "public_id": event.public_id,
                            "status": event.status,
                            "gaps": list(gaps),
                        }
                    )
                continue
            cohort_events.append(event)
        if not cohort_events:
            continue
        signup = signup_by_cohort.get(cohort_id)
        existing_series = signup.event_series if signup else None
        series_name = f"{cohort.course.title} ({cohort.identifier})"
        series_slug = f"{cohort.course.slug}-{cohort.identifier}"

        try:
            report = _reconcile_cohort(
                cohort=cohort,
                cohort_events=cohort_events,
                signup=signup,
                existing_series=existing_series,
                series_name=series_name,
                series_slug=series_slug,
                dry_run=dry_run,
            )
        except IntegrityError:
            # Defence in depth: one cohort's refused commit must not stop the
            # others; it is reported and the command exits non-zero.
            totals["cohorts_failed"] += 1
            continue

        totals["cohorts_processed"] += 1
        totals["series_created"] += int(report.series_created)
        totals["events_linked"] += report.linked_count
        totals["events_unchanged"] += report.unchanged_count
        totals["events_skipped_unrelated"] += report.skipped_unrelated_count

    return totals


def _reconcile_cohort(
    *,
    cohort: Cohort,
    cohort_events: list[Event],
    signup: CohortSignupEvents | None,
    existing_series: Any,
    series_name: str,
    series_slug: str,
    dry_run: bool,
) -> SeriesReconcileReport:
    """Link one cohort's complete events in its own transaction."""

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
                CohortSignupEvents.objects.create(cohort=cohort, event_series_id=report.series_id)
            elif signup.event_series_id is None:
                CohortSignupEvents.objects.filter(pk=signup.pk, event_series__isnull=True).update(
                    event_series_id=report.series_id
                )
    return report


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
        incomplete: list[dict[str, object]] = []
        totals = backfill_course_event_series(
            dry_run=dry_run, cohort_ref=cohort_ref, incomplete_out=incomplete
        )
        prefix = "[dry-run] " if dry_run else ""
        # Identifiers only: an operator completes or archives these first.
        for row in incomplete:
            self.stdout.write(
                f"{prefix}incomplete cohort={row['cohort']} event_pk={row['event_pk']} "
                f"public_id={row['public_id']} status={row['status']} "
                f"missing={','.join(str(g) for g in row['gaps'])}"  # type: ignore[attr-defined]
            )
        self.stdout.write(
            f"{prefix}cohorts={totals['cohorts_processed']} "
            f"series_created={totals['series_created']} "
            f"linked={totals['events_linked']} "
            f"unchanged={totals['events_unchanged']} "
            f"discovered_from_content={totals['discovered_from_content']} "
            f"ambiguous={totals['events_ambiguous']} "
            f"skipped_unrelated={totals['events_skipped_unrelated']} "
            f"incomplete_skipped={totals['events_incomplete_skipped']} "
            f"cohorts_failed={totals['cohorts_failed']}"
        )
        if totals["cohorts_failed"]:
            raise CommandError(f"{totals['cohorts_failed']} cohort(s) failed to commit")
