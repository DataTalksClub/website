from __future__ import annotations

import uuid
from datetime import timedelta

from community_base.events.models import Event, EventRegistration, EventSeries
from django.test import TestCase
from django.utils import timezone

from courses.models import Cohort, Course
from event_registrants.models import CohortSignupEvents
from events.cohorts import set_event_cohort
from events.management.commands.backfill_course_event_series import (
    backfill_course_event_series,
)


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
        set_event_cohort(
            new_event, "production-ai-agents-generative-media/2026"
        )
        new_event.refresh_from_db()
        self.assertEqual(new_event.event_series_id, signup.event_series_id)
