from pathlib import Path
from unittest import mock

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from core.page_cache import PAGE_CACHE_TABLE, reset_page_cache_state
from courses.models import Cohort
from courses.tests.dashboard_view_base import DashboardViewTestBase
from courses.views import dashboard as dashboard_view_module
from courses.views.dashboard_context import dashboard_context


class DashboardViewTestCase(DashboardViewTestBase):
    def dashboard_url(self):
        return reverse(
            "cohort_dashboard",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
            },
        )

    def test_dashboard_url_exists(self):
        url = self.dashboard_url()
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_dashboard_uses_correct_template(self):
        url = self.dashboard_url()
        response = self.client.get(url)
        self.assertTemplateUsed(response, "courses/dashboard.html")

    def test_dashboard_context_basic(self):
        url = self.dashboard_url()
        response = self.client.get(url)

        self.assertIn("course", response.context)
        self.assertIn("total_enrollments", response.context)
        self.assertIn("homework_stats", response.context)
        self.assertIn("homework_difficulty_stats", response.context)
        self.assertIn("project_passing_score", response.context)

        self.assertEqual(response.context["course"], self.course)
        self.assertEqual(response.context["total_enrollments"], 6)
        self.assertEqual(response.context["project_passing_score"], 70)

    def test_page_uses_the_shared_narrow_shell_like_its_sibling_task_surfaces(self):
        # A follow-up review (project-owner feedback, "too wide ... it's not
        # a landing page") replaced the page's own `.content-shell { max-width:
        # var(--shell); }` override -- the site's sole use of the wide 76rem
        # shell outside the homepage -- with the ordinary default every other
        # task surface actually renders at, homework statistics and the
        # leaderboard family included: neither overrides `.content-shell`,
        # so both already sit at the narrow, 56rem `--content-width`. The
        # per-section `.shell-breakout` escapes and the horizontal-scroll
        # wide table both stay gone -- reshaping into a row-list, not
        # scrolling sideways, is still how this page handles data too wide
        # for one line.
        body = (Path(__file__).resolve().parents[1] / "templates/courses/dashboard.html").read_text(
            encoding="utf-8"
        )

        self.assertNotIn(".content-shell {", body)
        self.assertNotIn("max-width: var(--shell);", body)
        self.assertNotIn("shell-breakout", body)
        self.assertNotIn("stats-scroll", body)
        self.assertNotIn("stats-table", body)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class DashboardSharedCacheTestCase(DashboardViewTestBase):
    """The dashboard depends on the cohort only: built once per cohort (intake 633ca85c)."""

    def setUp(self):
        super().setUp()
        reset_page_cache_state()

    def tearDown(self):
        reset_page_cache_state()
        super().tearDown()

    def dashboard_url(self, cohort=None):
        cohort = cohort or self.course
        return reverse(
            "cohort_dashboard",
            kwargs={"course_slug": cohort.course.slug, "cohort_identifier": cohort.identifier},
        )

    def _warm_queries(self):
        self.client.get(self.dashboard_url())
        with CaptureQueriesContext(connection) as warm:
            response = self.client.get(self.dashboard_url())
        self.assertEqual(response.status_code, 200)
        return sum(1 for query in warm if PAGE_CACHE_TABLE not in query["sql"])

    def test_context_is_built_once_per_cohort_for_every_viewer(self):
        other = Cohort.objects.create(slug="other-course", title="Other Course")
        with mock.patch.object(
            dashboard_view_module, "dashboard_context", wraps=dashboard_context
        ) as builder:
            self.client.force_login(self.user)
            first = self.client.get(self.dashboard_url())
            self.client.logout()
            second = self.client.get(self.dashboard_url())
            self.client.force_login(self.users[0])
            self.client.get(self.dashboard_url())
            self.client.get(self.dashboard_url(other))
        self.assertEqual(builder.call_count, 2)
        self.assertEqual(second.context["total_enrollments"], 6)
        self.assertEqual(second.context["course"], self.course)
        for key in ("total_enrollments", "avg_total_score", "homework_stats"):
            self.assertEqual(first.context[key], second.context[key], key)

    def test_warm_dashboard_spends_fewer_queries(self):
        with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=False):
            without = self._warm_queries()
        with_shared = self._warm_queries()
        self.assertLess(with_shared, without)
        self.assertLessEqual(with_shared, 2)
