"""Simultaneous signup-event jobs on PostgreSQL (intake 19573163).

Real threads, real connections, real row locks: several copies of the job
for one signup (a repeated confirm click, the confirm and the approval stage,
a retry racing the first attempt) and jobs for two signups of one person
whose cohorts share the same series all run at the same moment.  Each must
leave exactly one seat per eligible event and at most one confirmation email
per course registration.

SQLite has no row locks and serialises writers on the whole file, so this
module only runs on PostgreSQL (CI's ``core-postgres`` job).
"""

from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

from community_base.events.models import Event, EventRegistration, EventSeries
from community_base.mail.models import EmailDelivery
from django.db import close_old_connections, connection, connections
from django.test import TransactionTestCase
from django.utils import timezone

from accounts.models import User
from courses.models import Cohort, Course, CourseRegistration, RegistrationCampaign
from event_registrants import signup_events
from event_registrants.models import CohortSignupEvents
from event_registrants.registrant_mail import CONFIRMED_PURPOSE
from events.tests.cohort_fixtures import make_event


def run_together(callbacks):
    """Start every callback at the same instant, each on its own connection."""

    barrier = Barrier(len(callbacks))

    def run(callback):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            try:
                return callback()
            except Exception as error:  # surfaced in the assertion message
                return error
        finally:
            connections["default"].close()

    with ThreadPoolExecutor(max_workers=len(callbacks)) as pool:
        return list(pool.map(run, callbacks))


@unittest.skipUnless(connection.vendor == "postgresql", "needs PostgreSQL row locks")
class SimultaneousSignupEventJobsTests(TransactionTestCase):
    def setUp(self):
        mx = patch(
            "courses.email_validation._mx_records_for_domain",
            return_value=[SimpleNamespace(exchange="mx.example.net.", preference=10)],
        )
        mx.start()
        self.addCleanup(mx.stop)
        self.series = EventSeries.objects.create(name="Race Zoomcamp sessions", cadence="none")
        self.kickoff = make_event("Race Zoomcamp 2027 launch", days=10)
        self.session = make_event("Race Zoomcamp session 2", days=17)
        self.session3 = make_event("Race Zoomcamp session 3", days=24)
        self.past = make_event("Race Zoomcamp session 0", days=-5)
        for position, event in enumerate(
            (self.kickoff, self.session, self.session3, self.past), start=1
        ):
            # The kickoff is in the series too: the overlap must stay one seat.
            Event.objects.filter(pk=event.pk).update(
                event_series=self.series, series_position=position
            )
        self.eligible = {self.kickoff.pk, self.session.pk, self.session3.pk}
        self.account = User.objects.create_user(
            username="race@example.com", email="race@example.com", password="pw"
        )
        self.registration = self.signup("race-zoomcamp")

    def signup(self, slug):
        family = Course.objects.create(slug=slug, title=slug)
        cohort = Cohort.objects.create(
            course=family,
            slug=f"{slug}-2027",
            title=f"{slug} 2027",
            description="x",
            year=2027,
            start_date=timezone.localdate() + timedelta(days=40),
        )
        campaign = RegistrationCampaign.objects.create(
            slug=slug, title=slug, current_course=cohort, is_active=True
        )
        CohortSignupEvents.objects.create(
            cohort=cohort, kickoff_event=self.kickoff, event_series=self.series
        )
        return CourseRegistration.objects.create(
            campaign=campaign,
            course=cohort,
            user=self.account,
            email=self.account.email,
            name="Race Person",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.DATA_ENGINEER,
            email_confirmed=True,
            status=CourseRegistration.Status.APPROVED,
        )

    def job(self, registration_id):
        return lambda: signup_events.run_signup_events_job(
            None, {"registration_id": registration_id}
        )

    def mails(self):
        return EmailDelivery.objects.filter(
            template_key=CONFIRMED_PURPOSE, recipient_email="race@example.com"
        )

    def assert_one_seat_per_eligible_event(self):
        for event_id in self.eligible:
            self.assertEqual(
                EventRegistration.objects.filter(event_id=event_id).count(), 1, event_id
            )
        self.assertFalse(EventRegistration.objects.filter(event=self.past).exists())
        self.assertEqual(
            set(
                EventRegistration.objects.filter(user=self.account).values_list(
                    "event_id", flat=True
                )
            ),
            self.eligible,
        )

    def test_four_simultaneous_jobs_for_one_signup_make_one_seat_each_and_one_mail(self):
        results = run_together([self.job(self.registration.pk) for _ in range(4)])
        self.assertEqual(results, [None] * 4, results)
        self.assert_one_seat_per_eligible_event()
        self.assertEqual(self.mails().count(), 1)
        # Each seat is a normal confirmed seat tied to this signup.
        for seat in EventRegistration.objects.filter(user=self.account):
            self.assertEqual(seat.status, EventRegistration.Status.CONFIRMED)
            self.assertEqual(
                seat.acquisition_metadata["course_registration_id"], self.registration.pk
            )

    def test_simultaneous_jobs_for_two_signups_sharing_events_do_not_double_book(self):
        other = self.signup("race-zoomcamp-bootcamp")
        results = run_together(
            [
                self.job(self.registration.pk),
                self.job(other.pk),
                self.job(self.registration.pk),
                self.job(other.pk),
            ]
        )
        self.assertEqual(results, [None] * 4, results)
        self.assert_one_seat_per_eligible_event()
        # Only the signup whose job created seats sends its one email; the
        # other finds every seat taken and sends nothing.
        self.assertEqual(self.mails().count(), 1)

    def test_rerun_after_the_race_adds_nothing(self):
        run_together([self.job(self.registration.pk) for _ in range(2)])
        result = signup_events.register_signup_events(self.registration.pk)
        self.assertEqual(result.registered, [])
        self.assertEqual(set(result.existing), self.eligible)
        self.assert_one_seat_per_eligible_event()
        self.assertEqual(self.mails().count(), 1)
