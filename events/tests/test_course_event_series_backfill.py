from __future__ import annotations

import uuid
from datetime import timedelta
from io import StringIO

from community_base.events.models import Event, EventRegistration, EventSeries
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from courses.management.commands.backfill_course_event_series import (
    backfill_course_event_series,
)
from courses.models import Cohort, Course
from event_registrants.models import CohortSignupEvents
from events.cohorts import set_event_cohort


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
        self.mediagen_qa = Event.objects.create(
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
        self.unrelated_event = Event.objects.create(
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
        set_event_cohort(
            self.mediagen_qa, "production-ai-agents-generative-media/2026", hosts_qna=True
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
        new_event = Event.objects.create(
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
        mde_event = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=499,
            slug="modern-data-engineering-live",
            title="Modern Data Engineering Session",
            start_datetime=now + timedelta(days=1),
            status="upcoming",
            event_series=mde_series,
        )

        # Events without EventCohort rows (mirroring live seed examples)
        ev_465 = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=465,
            slug="mediagen-pre-course-qa",
            title="MediaGen Pre-Course Q&A",
            start_datetime=now + timedelta(days=1),
            status="upcoming",
        )
        ev_452 = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=452,
            slug="production-ai-agents-launch",
            title="Production AI Agents Launch Stream",
            start_datetime=now + timedelta(days=2),
            status="upcoming",
        )
        ev_463 = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=463,
            slug="preparatory-workshop",
            title="Preparatory Workshop",
            description="Prepare for /courses/production-ai-agents-generative-media/2026.",
            start_datetime=now + timedelta(days=3),
            status="upcoming",
        )
        ev_473 = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=473,
            slug="de-zoomcamp-2027-qa-1",
            title="Data Engineering Zoomcamp 2027 Q&A 1",
            start_datetime=now + timedelta(days=4),
            status="upcoming",
        )
        ev_474 = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=474,
            slug="de-zoomcamp-2027-qa-2",
            title="Data Engineering Zoomcamp 2027 Q&A 2",
            start_datetime=now + timedelta(days=5),
            status="upcoming",
        )
        ev_447 = Event.objects.create(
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
