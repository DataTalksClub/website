from __future__ import annotations

import importlib
import unittest
import uuid
from datetime import timedelta
from io import StringIO

from community_base.events.models import Event, EventHost, EventRegistration, EventSeries, Host
from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.utils import timezone

from courses.management.commands.backfill_course_event_series import (
    backfill_course_event_series,
)
from courses.models import Cohort, Course
from event_registrants.models import CohortSignupEvents, EventCohort
from events.cohorts import set_event_cohort
from events.identity import encode_event_tags
from events.publication import completeness_gaps

TRIGGERS = importlib.import_module("event_registrants.migrations.0016_event_art_satisfies_picture")


def _complete_event(**fields):
    """An event with a type, a speaker and a description (the completeness rule)."""

    fields.setdefault("description", "What the event is about.")
    fields.setdefault("tags", encode_event_tags(event_type="webinar", season=None, episode=None))
    event = Event.objects.create(**fields)
    host = Host.objects.create(name="Jane Doe", slug=f"speaker-{event.public_id}-{event.pk}")
    EventHost.objects.create(event=event, host=host, role="speaker")
    assert completeness_gaps(event) == (), completeness_gaps(event)
    return event


def _incomplete_legacy_event(**fields):
    """A legacy row written before the rule: no type, no speaker, no description."""

    return Event.objects.create(**fields)


class CourseEventSeriesBackfillTests(TestCase):
    def setUp(self):
        now = timezone.now()
        self.course = Course.objects.create(
            slug="production-ai-agents-generative-media",
            title="Production AI Agents & Generative Media",
        )
        self.cohort = Cohort.objects.create(
            course=self.course,
            identifier="2026",
            slug="production-ai-agents-generative-media-2026",
            title="2026",
        )
        self.mediagen_qa = _complete_event(
            content_id=uuid.uuid4(),
            public_id=547,
            slug="mediagen-qa",
            title="MediaGen Q&A",
            start_datetime=now + timedelta(days=2),
            status="upcoming",
        )
        self.unrelated_series = EventSeries.objects.create(
            name="Unrelated Series", slug="unrelated-series", cadence="none"
        )
        self.unrelated_event = _complete_event(
            content_id=uuid.uuid4(),
            public_id=548,
            slug="unrelated-event",
            title="Unrelated Event",
            start_datetime=now + timedelta(days=3),
            status="upcoming",
            event_series=self.unrelated_series,
        )
        self.registration = EventRegistration.objects.create(
            event=self.mediagen_qa,
            normalized_email="learner@dtc.test",
            status=EventRegistration.Status.CONFIRMED,
        )
        # A legacy cohort link written before assignment created the series
        # (the state the production backfill repairs).
        EventCohort.objects.create(
            event=self.mediagen_qa, cohort=self.cohort, hosts_cohort_qna=True
        )

    def test_backfill_links_mediagen_qa_idempotently_and_preserves_registrations(self):
        first = backfill_course_event_series()
        self.assertEqual(first["cohorts_processed"], 1)
        self.assertEqual(first["series_created"], 1)
        self.assertEqual(first["events_linked"], 1)

        self.mediagen_qa.refresh_from_db()
        self.assertIsNotNone(self.mediagen_qa.event_series)
        signup = CohortSignupEvents.objects.get(cohort=self.cohort)
        self.assertEqual(signup.event_series_id, self.mediagen_qa.event_series_id)

        # Second run is completely idempotent and preserves registration & unrelated series.
        second = backfill_course_event_series()
        self.assertEqual(second["series_created"], 0)
        self.assertEqual(second["events_linked"], 0)
        self.assertEqual(second["events_unchanged"], 1)

        self.unrelated_event.refresh_from_db()
        self.assertEqual(self.unrelated_event.event_series_id, self.unrelated_series.pk)
        self.assertTrue(
            EventRegistration.objects.filter(
                pk=self.registration.pk, event=self.mediagen_qa
            ).exists()
        )

        # Ongoing association via set_event_cohort attaches new cohort event to the series.
        new_event = _complete_event(
            content_id=uuid.uuid4(),
            public_id=549,
            slug="mediagen-followup",
            title="MediaGen Followup",
            start_datetime=timezone.now() + timedelta(days=5),
            status="upcoming",
        )
        set_event_cohort(new_event, "production-ai-agents-generative-media/2026")
        new_event.refresh_from_db()
        self.assertEqual(new_event.event_series_id, signup.event_series_id)

    def test_backfill_discovers_course_events_without_preexisting_event_cohort(self):
        now = timezone.now()
        de_course = Course.objects.create(
            slug="data-engineering-zoomcamp", title="Data Engineering Zoomcamp"
        )
        de_2027 = Cohort.objects.create(
            course=de_course,
            identifier="2027",
            year=2027,
            slug="data-engineering-zoomcamp-2027",
            title="2027",
        )
        ml_course = Course.objects.create(slug="ml-zoomcamp", title="Machine Learning Zoomcamp")
        ml_2026 = Cohort.objects.create(
            course=ml_course,
            identifier="2026",
            year=2026,
            slug="ml-zoomcamp-2026",
            title="2026",
        )
        mde_series = EventSeries.objects.create(
            name="Modern Data Engineering", slug="modern-data-engineering", cadence="weekly"
        )
        mde_event = _complete_event(
            content_id=uuid.uuid4(),
            public_id=499,
            slug="modern-data-engineering-live",
            title="Modern Data Engineering Session",
            start_datetime=now + timedelta(days=1),
            status="upcoming",
            event_series=mde_series,
        )

        # Events without EventCohort rows (mirroring live seed examples)
        ev_465 = _complete_event(
            content_id=uuid.uuid4(),
            public_id=465,
            slug="mediagen-pre-course-qa",
            title="MediaGen Pre-Course Q&A",
            start_datetime=now + timedelta(days=1),
            status="upcoming",
        )
        ev_452 = _complete_event(
            content_id=uuid.uuid4(),
            public_id=452,
            slug="production-ai-agents-launch",
            title="Production AI Agents Launch Stream",
            start_datetime=now + timedelta(days=2),
            status="upcoming",
        )
        ev_463 = _complete_event(
            content_id=uuid.uuid4(),
            public_id=463,
            slug="preparatory-workshop",
            title="Preparatory Workshop",
            description="Prepare for /courses/production-ai-agents-generative-media/2026.",
            start_datetime=now + timedelta(days=3),
            status="upcoming",
        )
        ev_473 = _complete_event(
            content_id=uuid.uuid4(),
            public_id=473,
            slug="de-zoomcamp-2027-qa-1",
            title="Data Engineering Zoomcamp 2027 Q&A 1",
            start_datetime=now + timedelta(days=4),
            status="upcoming",
        )
        ev_474 = _complete_event(
            content_id=uuid.uuid4(),
            public_id=474,
            slug="de-zoomcamp-2027-qa-2",
            title="Data Engineering Zoomcamp 2027 Q&A 2",
            start_datetime=now + timedelta(days=5),
            status="upcoming",
        )
        ev_447 = _complete_event(
            content_id=uuid.uuid4(),
            public_id=447,
            slug="ml-zoomcamp-2026-launch",
            title="ML Zoomcamp 2026 Launch",
            start_datetime=now + timedelta(days=6),
            status="upcoming",
        )

        dry = backfill_course_event_series(dry_run=True)
        self.assertEqual(dry["discovered_from_content"], 6)
        # The operator entry point is a registered manage.py command.
        out = StringIO()
        call_command("backfill_course_event_series", "--dry-run", stdout=out)
        self.assertIn("discovered_from_content", out.getvalue())
        ev_465.refresh_from_db()
        self.assertIsNone(ev_465.event_series_id)

        applied = backfill_course_event_series(dry_run=False)
        self.assertEqual(applied["discovered_from_content"], 6)
        for ev in (ev_465, ev_452, ev_463, ev_473, ev_474, ev_447):
            ev.refresh_from_db()
            self.assertIsNotNone(ev.event_series_id)

        self.assertEqual(ev_465.event_series_id, ev_452.event_series_id)
        self.assertEqual(ev_465.event_series_id, ev_463.event_series_id)
        self.assertEqual(ev_473.event_series_id, ev_474.event_series_id)
        self.assertEqual(
            CohortSignupEvents.objects.get(cohort=de_2027).event_series_id,
            ev_473.event_series_id,
        )
        self.assertEqual(
            CohortSignupEvents.objects.get(cohort=ml_2026).event_series_id,
            ev_447.event_series_id,
        )

        # Unrelated Modern Data Engineering series assignment is preserved.
        mde_event.refresh_from_db()
        self.assertEqual(mde_event.event_series_id, mde_series.pk)


class IncompleteLegacyEventTests(TestCase):
    """An incomplete legacy event never reaches the cohort transaction."""

    def setUp(self):
        super().setUp()
        # On PostgreSQL the completeness triggers are deferred to COMMIT, which
        # Django's TestCase forces at teardown; deleting a whole event is
        # always allowed, so leave no incomplete row behind.
        self.addCleanup(lambda: Event.objects.filter(pk=self.legacy.pk).delete())
        now = timezone.now()
        course = Course.objects.create(
            slug="production-ai-agents-generative-media",
            title="Production AI Agents & Generative Media",
        )
        self.cohort = Cohort.objects.create(
            course=course,
            identifier="2026",
            slug="production-ai-agents-generative-media-2026",
            title="2026",
        )
        self.complete = _complete_event(
            content_id=uuid.uuid4(),
            public_id=467,
            slug="mediagen-week-1-qa",
            title="MediaGen Week 1 Q&A",
            start_datetime=now + timedelta(days=1),
            status="upcoming",
        )
        self.legacy = _incomplete_legacy_event(
            content_id=uuid.uuid4(),
            public_id=425,
            slug="mediagen-legacy-stream",
            title="MediaGen Legacy Stream",
            start_datetime=now - timedelta(days=30),
            status="completed",
        )

    def test_dry_run_and_apply_set_aside_and_report_the_incomplete_event(self):
        incomplete: list[dict[str, object]] = []
        dry = backfill_course_event_series(dry_run=True, incomplete_out=incomplete)
        self.assertEqual(dry["events_incomplete_skipped"], 1)
        self.assertEqual(dry["events_linked"], 1)
        self.assertEqual(
            incomplete,
            [
                {
                    "cohort": "production-ai-agents-generative-media/2026",
                    "event_pk": self.legacy.pk,
                    "public_id": 425,
                    "status": "completed",
                    "gaps": ["type", "speakers", "description"],
                }
            ],
        )

        out = StringIO()
        call_command("backfill_course_event_series", stdout=out)
        self.assertIn("public_id=425", out.getvalue())
        self.assertIn("missing=type,speakers,description", out.getvalue())
        self.assertIn("incomplete_skipped=1 cohorts_failed=0", out.getvalue())
        self.complete.refresh_from_db()
        self.legacy.refresh_from_db()
        self.assertIsNotNone(self.complete.event_series_id)
        self.assertIsNone(self.legacy.event_series_id)

    def test_retired_and_superseded_rows_are_never_discovered(self):
        now = timezone.now()
        archived = _complete_event(
            content_id=uuid.uuid4(),
            public_id=476,
            slug="mediagen-superseded-draft",
            title="SUPERSEDED by event 475 - MediaGen Q&A duplicate draft, do not publish",
            start_datetime=now + timedelta(days=4),
            status="archived",
        )
        draft = _complete_event(
            content_id=uuid.uuid4(),
            public_id=478,
            slug="mediagen-superseded-other",
            title="Superseded MediaGen Q&A",
            start_datetime=now + timedelta(days=4),
            status="draft",
        )
        totals = backfill_course_event_series()
        self.assertEqual(totals["events_linked"], 1)
        for event in (archived, draft):
            event.refresh_from_db()
            self.assertIsNone(event.event_series_id)

    def test_replay_after_a_partial_run_links_only_what_is_missing(self):
        first = backfill_course_event_series()
        self.assertEqual((first["series_created"], first["events_linked"]), (1, 1))
        # The operator completes the legacy event; the replay links it alone.
        host = Host.objects.create(name="Jane Doe", slug="legacy-speaker")
        EventHost.objects.create(event=self.legacy, host=host, role="speaker")
        Event.objects.filter(pk=self.legacy.pk).update(
            description="Recording of the stream.",
            tags=encode_event_tags(event_type="webinar", season=None, episode=None),
        )
        second = backfill_course_event_series()
        self.assertEqual(second["series_created"], 0)
        self.assertEqual(second["events_linked"], 1)
        self.assertEqual(second["events_incomplete_skipped"], 0)
        self.legacy.refresh_from_db()
        self.complete.refresh_from_db()
        self.assertEqual(self.legacy.event_series_id, self.complete.event_series_id)


@unittest.skipUnless(connection.vendor == "postgresql", "constraint triggers are PostgreSQL-only")
class IncompleteLegacyEventPostgresTests(IncompleteLegacyEventTests):
    """The deployed engine: the completeness triggers accept what the backfill writes.

    Before the fix the cohort transaction updated the incomplete event and
    PostgreSQL refused the commit ("must have a type, a speaker and a
    description").  Firing the deferred triggers, as COMMIT would, now passes.
    """

    def setUp(self):
        # Production's legacy row was committed before the rule existed, so
        # it never queues a check of its own. Model that: write the fixtures
        # with the triggers disabled, flush the other deferred checks, then
        # enable them (ALTER TABLE refuses pending trigger events). From here
        # on only the backfill's own writes are checked at the commit point.
        with connection.cursor() as cursor:
            cursor.execute(TRIGGERS.ENABLE_SQL.replace(" ENABLE TRIGGER ", " DISABLE TRIGGER "))
        super().setUp()
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            cursor.execute("SET CONSTRAINTS ALL DEFERRED")
            cursor.execute(TRIGGERS.ENABLE_SQL)

    def _commit_point(self) -> None:
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            cursor.execute("SET CONSTRAINTS ALL DEFERRED")

    def test_the_commit_point_accepts_the_backfill(self):
        totals = backfill_course_event_series()
        self._commit_point()
        self.assertEqual(totals["events_linked"], 1)
        self.assertEqual(totals["cohorts_failed"], 0)


class CohortAssignmentCreatesTheCourseSeriesTests(TestCase):
    """Ordinary Studio/API cohort assignment needs no backfill for a new cohort."""

    def setUp(self):
        self.course = Course.objects.create(slug="llm-zoomcamp", title="LLM Zoomcamp")
        self.cohort = Cohort.objects.create(
            course=self.course, identifier="2027", slug="llm-zoomcamp-2027", title="2027"
        )
        self.now = timezone.now()

    def _event(self, public_id, **fields):
        return _complete_event(
            content_id=uuid.uuid4(),
            public_id=public_id,
            slug=f"llm-event-{public_id}",
            title=f"LLM Zoomcamp 2027 event {public_id}",
            start_datetime=self.now + timedelta(days=public_id - 900),
            status="upcoming",
            **fields,
        )

    def test_a_fresh_cohort_gets_one_series_and_every_event_joins_it(self):
        self.assertFalse(CohortSignupEvents.objects.filter(cohort=self.cohort).exists())
        first = self._event(901)
        set_event_cohort(first, "llm-zoomcamp/2027", hosts_qna=True)
        first.refresh_from_db()
        binding = CohortSignupEvents.objects.get(cohort=self.cohort)
        self.assertIsNotNone(first.event_series_id)
        self.assertEqual(binding.event_series_id, first.event_series_id)
        self.assertEqual(first.event_series.slug, "llm-zoomcamp-2027")
        self.assertEqual(first.event_series.name, "LLM Zoomcamp (2027)")

        second = self._event(902)
        set_event_cohort(second, "llm-zoomcamp/2027")
        second.refresh_from_db()
        self.assertEqual(second.event_series_id, first.event_series_id)
        self.assertEqual(EventSeries.objects.filter(slug__startswith="llm-zoomcamp").count(), 1)
        self.assertNotEqual(first.series_position, second.series_position)

    def test_an_explicit_unrelated_series_is_kept(self):
        other = EventSeries.objects.create(name="Office hours", slug="office-hours", cadence="none")
        event = self._event(903, event_series=other)
        set_event_cohort(event, "llm-zoomcamp/2027")
        event.refresh_from_db()
        self.assertEqual(event.event_series_id, other.pk)
        self.assertFalse(
            CohortSignupEvents.objects.filter(
                cohort=self.cohort, event_series__isnull=False
            ).exists()
        )

    def test_an_incomplete_event_joins_the_cohort_but_waits_for_its_series(self):
        legacy = _incomplete_legacy_event(
            content_id=uuid.uuid4(),
            public_id=904,
            slug="llm-legacy",
            title="LLM legacy",
            start_datetime=self.now,
            status="upcoming",
        )
        self.addCleanup(lambda: Event.objects.filter(pk=legacy.pk).delete())
        set_event_cohort(legacy, "llm-zoomcamp/2027")
        legacy.refresh_from_db()
        self.assertIsNone(legacy.event_series_id)


class CourseSeriesPublicLinksTests(TestCase):
    """The course cohort page and its course series link to each other."""

    def setUp(self):
        course = Course.objects.create(slug="de-zoomcamp-links", title="Data Engineering Zoomcamp")
        self.cohort = Cohort.objects.create(
            course=course, identifier="2027", slug="de-zoomcamp-links-2027", title="2027"
        )
        # A content-discovered event: series membership only, no EventCohort row.
        self.event = _complete_event(
            content_id=uuid.uuid4(),
            public_id=96_001,
            slug="de-2027-launch",
            title="Data Engineering Zoomcamp 2027 launch",
            start_datetime=timezone.now() + timedelta(days=3),
            status="upcoming",
        )
        backfill_course_event_series()
        self.event.refresh_from_db()
        self.series = self.event.event_series

    def test_the_series_page_links_back_to_its_cohort_without_event_cohort_rows(self):
        self.assertIsNotNone(self.series)
        response = self.client.get(f"/events/series/{self.series.slug}")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-testid="series-course-link"')
        self.assertContains(response, 'href="/courses/de-zoomcamp-links/2027"')
        self.assertContains(response, "Course: Data Engineering Zoomcamp 2027")
        # The link lives inside the page's one main landmark.
        self.assertEqual(response.content.decode().count("<main"), 1)

    def test_the_cohort_page_links_to_its_series_unless_hidden(self):
        from courses.views.course import cohort_series_path

        self.assertEqual(cohort_series_path(self.cohort), f"/events/series/{self.series.slug}")
        EventSeries.objects.filter(pk=self.series.pk).update(visibility="hidden")
        self.assertEqual(cohort_series_path(self.cohort), "")
        EventSeries.objects.filter(pk=self.series.pk).update(visibility="public", is_active=False)
        self.assertEqual(cohort_series_path(self.cohort), "")

    def test_the_cohort_page_renders_the_series_link(self):
        response = self.client.get("/courses/de-zoomcamp-links/2027")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-testid="cohort-events-link"')
        self.assertContains(response, f'href="/events/series/{self.series.slug}"')
