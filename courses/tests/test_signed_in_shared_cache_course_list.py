"""Signed-in /courses reads its catalogue from the shared public cache (intake 633ca85c).

The catalogue -- cohorts, family cards, registration counts and stats -- is
the same for every reader, so it is built once in ``core.shared_public_cache``;
only the reader's enrolled / registered marks and unconfirmed-registration
banner are computed per request.  On 9 Dec 2026 a warm signed-in render
still spent 12 statements on the catalogue.
"""

from __future__ import annotations

import re
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from content.tests.test_public_page_query_budgets import _drop_process_caches
from core.page_cache import PAGE_CACHE_TABLE, reset_page_cache_state
from courses.models import Course, CourseRegistration, Enrollment, RegistrationCampaign
from courses.views import course_list as course_list_view
from test_support.course_catalog import make_cohort

_TOKEN = re.compile(rb'value="[A-Za-z0-9]{32,}"|:[0-9A-Za-z]{6}:[A-Za-z0-9_-]{43}')


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class SignedInCourseListSharedCacheTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()
        today = timezone.localdate()
        running = Course.objects.create(slug="running-family", title="Running Zoomcamp")
        self.running = make_cohort(
            running, today.year, start_date=today - timedelta(days=20), homework_count=1
        )
        upcoming = Course.objects.create(slug="upcoming-family", title="Upcoming Zoomcamp")
        self.upcoming = make_cohort(upcoming, today.year + 1, start_date=today + timedelta(days=30))
        self.campaign = RegistrationCampaign.objects.create(
            slug="upcoming-family", title="Upcoming Zoomcamp", current_course=self.upcoming
        )
        users = get_user_model()
        self.alice = users.objects.create_user(
            username="list-cache-alice",
            email="list-cache-alice@example.invalid",
            first_name="Alicelistname",
        )
        self.bob = users.objects.create_user(
            username="list-cache-bob",
            email="list-cache-bob@example.invalid",
            first_name="Boblistname",
        )
        # Alice is enrolled in the running cohort and registered for the
        # upcoming one; Bob is neither.
        Enrollment.objects.create(student=self.alice, course=self.running)
        CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.upcoming,
            user=self.alice,
            email=self.alice.email,
            email_normalized=self.alice.email.lower(),
        )
        self.path = reverse("course_list")

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _get(self, user):
        if user is None:
            self.client.logout()
        else:
            self.client.force_login(user)
        response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200)
        return response

    def _warm_queries(self, user) -> list[str]:
        self._get(user)
        with CaptureQueriesContext(connection) as warm:
            self.assertEqual(self.client.get(self.path).status_code, 200)
        # Production keeps the shared cache in Redis; only the test settings
        # back it with a database table, so its reads are not page queries.
        return [query["sql"] for query in warm if PAGE_CACHE_TABLE not in query["sql"]]

    def test_warm_signed_in_course_list_runs_at_most_six_statements(self) -> None:
        with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=False):
            without = self._warm_queries(self.alice)
        with_shared = self._warm_queries(self.alice)
        self.assertLess(len(with_shared), len(without))
        self.assertLessEqual(len(with_shared), 6, "\n".join(with_shared))

    def test_catalogue_is_built_once_for_every_reader(self) -> None:
        with mock.patch.object(
            course_list_view,
            "public_course_list_context",
            wraps=course_list_view.public_course_list_context,
        ) as builder:
            for user in (self.alice, self.bob, None, self.alice):
                self._get(user)
        self.assertEqual(builder.call_count, 1)

    def _marks(self, user) -> dict[int, tuple[bool, bool]]:
        request = self.client.get(self.path).wsgi_request
        request.user = user
        context = course_list_view.course_list_context(request)
        cohorts = [*context["active_courses"], *context["open_registration_courses"]]
        return {
            cohort.pk: (
                bool(getattr(cohort, "is_enrolled", False)),
                bool(getattr(cohort, "is_registered", False)),
            )
            for cohort in cohorts
        }

    def test_enrolled_and_registered_marks_stay_per_user(self) -> None:
        from core.request_cache import bind_request_memo, reset_request_memo

        self._get(self.bob)  # Bob warms the shared entry first.
        for user, expected in (
            (self.alice, {self.running.pk: (True, False), self.upcoming.pk: (False, True)}),
            (self.bob, {self.running.pk: (False, False), self.upcoming.pk: (False, False)}),
            (self.alice, {self.running.pk: (True, False), self.upcoming.pk: (False, True)}),
        ):
            with self.subTest(user=user.username):
                token = bind_request_memo()
                try:
                    self.assertEqual(self._marks(user), expected)
                finally:
                    reset_request_memo(token)

    def test_body_is_unchanged_by_the_shared_cache(self) -> None:
        for user in (self.alice, self.bob):
            with self.subTest(user=user.username):
                with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=False):
                    plain = self._get(user).content
                self._get(user)
                cached = self._get(user).content
                self.assertEqual(_TOKEN.sub(b"", cached), _TOKEN.sub(b"", plain))

    def test_shared_entry_holds_no_per_user_content(self) -> None:
        import base64

        secrets: list[bytes] = []
        for user in (self.alice, self.bob):
            self._get(user)
            secrets.extend(value.encode() for value in (user.email, user.username, user.first_name))
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT value FROM {PAGE_CACHE_TABLE} WHERE cache_key LIKE %s",
                ["%anon-page:shared:%course-list%"],
            )
            stored = [base64.b64decode(value) for (value,) in cursor.fetchall()]
        self.assertTrue(stored, "/courses stored no shared public value")
        for value in stored:
            for secret in secrets:
                self.assertNotIn(secret, value)
            self.assertNotIn(b"is_enrolled", value)
            self.assertNotIn(b"is_registered", value)
            self.assertNotIn(b"unconfirmed_registrations", value)

    def test_a_content_write_shows_fresh_data(self) -> None:
        self._get(self.alice)
        with self.captureOnCommitCallbacks(execute=True):
            family = self.running.course
            family.title = "Renamed Running Zoomcamp"
            family.save()
        self.assertIn(b"Renamed Running Zoomcamp", self._get(self.alice).content)

    def test_refresher_stores_the_catalogue(self) -> None:
        path = course_list_view.refresh_course_list_public_entry()
        self.assertEqual(path, self.path)
        with mock.patch.object(
            course_list_view,
            "public_course_list_context",
            wraps=course_list_view.public_course_list_context,
        ) as builder:
            self._get(self.alice)
        self.assertEqual(builder.call_count, 0)
