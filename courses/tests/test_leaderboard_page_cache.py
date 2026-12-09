"""The anonymous leaderboard is page-cached and dropped when scores change (intake 633ca85c).

Scores, positions and leaderboard visibility live in learner rows that never
bump the page-cache generation, so the cohort's stored leaderboard pages are
dropped by ``invalidate_leaderboard_cache`` (and ``update_leaderboard``)
instead.  Signed-in readers, who see their own row highlighted, never get the
stored page.
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from core.page_cache import reset_page_cache_state
from courses.leaderboard import update_leaderboard
from courses.models import Course, Enrollment
from courses.views.course_leaderboard_data import invalidate_leaderboard_cache
from test_support.course_catalog import make_cohort


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class AnonymousLeaderboardPageCacheTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        reset_page_cache_state()
        # The leaderboard's own data cache is keyed by cohort id, which the
        # test database reuses across tests.
        cache.clear()
        family = Course.objects.create(slug="board-family", title="Board Zoomcamp")
        self.cohort = make_cohort(family, 2026)
        users = get_user_model()
        self.alice = users.objects.create_user(
            username="board-alice", email="board-alice@example.invalid"
        )
        self.enrollment = Enrollment.objects.create(
            student=self.alice,
            course=self.cohort,
            display_name="Quiet Otter",
            total_score=42,
        )
        self.path = reverse(
            "cohort_leaderboard",
            kwargs={"course_slug": family.slug, "cohort_identifier": self.cohort.identifier},
        )
        self.legacy_path = reverse("leaderboard", kwargs={"course_slug": self.cohort.slug})

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _anonymous(self, path=None):
        self.client.logout()
        self.client.cookies.clear()
        response = self.client.get(path or self.path)
        self.assertEqual(response.status_code, 200)
        return response

    def test_second_anonymous_request_is_a_hit(self) -> None:
        for path in (self.path, self.legacy_path):
            with self.subTest(path=path):
                self.assertNotEqual(self._anonymous(path).headers.get("X-Page-Cache"), "HIT")
                hit = self._anonymous(path)
                self.assertEqual(hit.headers.get("X-Page-Cache"), "HIT")
                self.assertContains(hit, "Quiet Otter")

    def test_score_change_drops_the_stored_pages(self) -> None:
        self._anonymous()
        self._anonymous(self.legacy_path)
        with self.captureOnCommitCallbacks(execute=True):
            Enrollment.objects.filter(pk=self.enrollment.pk).update(display_name="Loud Heron")
            invalidate_leaderboard_cache(self.cohort.id)
        for path in (self.path, self.legacy_path):
            with self.subTest(path=path):
                fresh = self._anonymous(path)
                self.assertNotEqual(fresh.headers.get("X-Page-Cache"), "HIT")
                self.assertContains(fresh, "Loud Heron")

    def test_rescoring_drops_the_stored_page(self) -> None:
        self._anonymous()
        self.assertEqual(self._anonymous().headers.get("X-Page-Cache"), "HIT")
        with self.captureOnCommitCallbacks(execute=True):
            update_leaderboard(self.cohort)
        self.assertNotEqual(self._anonymous().headers.get("X-Page-Cache"), "HIT")

    def test_other_cohorts_stay_cached(self) -> None:
        self._anonymous()
        other = make_cohort(self.cohort.course, 2027)
        with self.captureOnCommitCallbacks(execute=True):
            invalidate_leaderboard_cache(other.id)
        self.assertEqual(self._anonymous().headers.get("X-Page-Cache"), "HIT")

    def test_signed_in_reader_never_gets_the_stored_page(self) -> None:
        self._anonymous()
        self._anonymous()
        self.client.force_login(self.alice)
        response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.headers.get("X-Page-Cache"), "HIT")
        self.assertContains(response, "Display name: Quiet Otter")

    def test_paginated_pages_are_not_stored(self) -> None:
        self.client.get(f"{self.path}?page=1")
        self.assertNotEqual(
            self.client.get(f"{self.path}?page=1").headers.get("X-Page-Cache"), "HIT"
        )
