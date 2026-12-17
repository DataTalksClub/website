"""Leaderboard enumeration costs almost nothing (intake 9da950e8).

A crawler opens every learner's score breakdown and the same URLs without the
trailing slash.  Three things keep that cheap:

* the anonymous breakdown is rendered without storing a page or a breakdown
  value (most URLs are asked for once; intake 2a615bbd);
* an unmatched leaderboard URL (a 404) runs no database statement and no
  template render;
* one anonymous client over its budget, or all anonymous clients together over
  the route-wide breakdown budget, get 429 with ``Retry-After`` while a
  signed-in learner is never limited.
"""

from __future__ import annotations

from typing import Any

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from core.access_log_context import PAGE_CACHE_ENVIRON_KEY
from core.page_cache import reset_page_cache_state
from courses.models import Course, Enrollment
from courses.views.course_leaderboard_breakdown import invalidate_enrollment_breakdown_cache
from courses.views.course_leaderboard_data import invalidate_leaderboard_cache
from test_support.course_catalog import make_cohort

# Typed as Any so mypy accepts it as **extra on Client.get.
VIEWER: dict[str, Any] = {"HTTP_X_FORWARDED_FOR": "203.0.113.7, 198.51.100.20"}


class LeaderboardFixture(TestCase):
    def setUp(self) -> None:
        super().setUp()
        reset_page_cache_state()
        self.addCleanup(reset_page_cache_state)
        cache.clear()
        self.family = Course.objects.create(slug="crawl-family", title="Crawl Zoomcamp")
        self.cohort = make_cohort(self.family, 2026)
        users = get_user_model()
        self.learner = users.objects.create_user(
            username="crawl-learner", email="crawl-learner@example.invalid"
        )
        self.enrollment = Enrollment.objects.create(
            student=self.learner, course=self.cohort, display_name="Quiet Otter", total_score=42
        )
        self.breakdown = reverse(
            "cohort_leaderboard_score_breakdown",
            kwargs={
                "course_slug": self.family.slug,
                "cohort_identifier": self.cohort.identifier,
                "enrollment_id": self.enrollment.id,
            },
        )


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class BreakdownPageCacheTests(LeaderboardFixture):
    """The anonymous breakdown is rendered, never stored (intake 2a615bbd)."""

    def test_anonymous_breakdown_writes_no_page_or_breakdown_value(self) -> None:
        from test_support.cache_calls import count_cache_calls

        self.client.get("/sponsors", **VIEWER)  # warm process-level stamps
        with count_cache_calls() as calls:
            first = self.client.get(self.breakdown, **VIEWER)
        self.assertEqual(first.status_code, 200)
        self.assertContains(first, "Quiet Otter")
        self.assertNotIn(b"csrfmiddlewaretoken", first.content)
        writes = [call for call in calls.calls if call.endswith((".set", ".set_many"))]
        self.assertEqual(writes, [], calls)
        self.assertNotIn("anonymous_pages.set", calls.calls)
        self.assertLessEqual(calls.total, 5, calls)
        second = self.client.get(self.breakdown, **VIEWER)
        self.assertNotEqual(second.headers.get("X-Page-Cache"), "HIT")

    def test_score_and_record_changes_show_at_once(self) -> None:
        self.client.get(self.breakdown, **VIEWER)
        Enrollment.objects.filter(pk=self.enrollment.pk).update(display_name="Loud Heron")
        self.assertContains(self.client.get(self.breakdown, **VIEWER), "Loud Heron")
        invalidate_leaderboard_cache(self.cohort.id)
        invalidate_enrollment_breakdown_cache(self.enrollment.id)
        self.assertContains(self.client.get(self.breakdown, **VIEWER), "Loud Heron")

    def test_signed_in_reader_gets_the_flag_dialog_and_never_the_stored_page(self) -> None:
        self.client.get(self.breakdown, **VIEWER)
        self.client.force_login(self.learner)
        response = self.client.get(self.breakdown, **VIEWER)
        self.assertNotEqual(response.headers.get("X-Page-Cache"), "HIT")
        self.assertContains(response, 'id="leaderboard-flag-dialog"')

    def test_anonymous_flag_link_leads_to_sign_in(self) -> None:
        response = self.client.get(self.breakdown, **VIEWER)
        complaint = reverse(
            "cohort_leaderboard_complaint",
            kwargs={
                "course_slug": self.family.slug,
                "cohort_identifier": self.cohort.identifier,
                "enrollment_id": self.enrollment.id,
            },
        )
        self.assertContains(response, "Flag this record")
        self.assertNotContains(response, 'id="leaderboard-flag-dialog"')
        self.assertContains(response, f"/accounts/login/?next={complaint}")


class UnmatchedLeaderboardNotFoundTests(LeaderboardFixture):
    def test_slashless_numeric_leaderboard_404_runs_no_database_statement(self) -> None:
        base = f"/courses/{self.family.slug}/2026/leaderboard/"
        self.client.get(f"{base}1")  # The first 404 of a process renders once.
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(f"{base}{self.enrollment.id}", **VIEWER)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(captured.captured_queries, [])
        self.assertIn("public", response.headers.get("Cache-Control", ""))
        # The page's own sign-in link still returns to the requested path.
        self.assertContains(
            response,
            f"next=%2Fcourses%2F{self.family.slug}%2F2026%2Fleaderboard%2F{self.enrollment.id}",
            status_code=404,
        )
        self.assertNotContains(response, "dtc-404-sentinel", status_code=404)

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_anonymous_unmatched_path_is_resolved_once(self) -> None:
        from unittest import mock

        from django.core.handlers.base import BaseHandler

        path = f"/courses/{self.family.slug}/2026/leaderboard/{self.enrollment.id}"
        self.client.get(path)  # The first 404 of a process renders once.
        original = BaseHandler.resolve_request
        with mock.patch.object(
            BaseHandler, "resolve_request", autospec=True, side_effect=original
        ) as second_resolve:
            anonymous = self.client.get(path, **VIEWER)
            with_cookie = self.client.get(path, HTTP_COOKIE="theme=dark", **VIEWER)
        self.assertEqual(anonymous.status_code, 404)
        self.assertEqual(with_cookie.status_code, 404)
        self.assertEqual(anonymous.content, with_cookie.content)
        self.assertIn("public", anonymous.headers.get("Cache-Control", ""))
        # Only the request with a cookie went down the stack to Django's resolve.
        self.assertEqual(second_resolve.call_count, 1)

    def test_cached_404_body_matches_a_fresh_render(self) -> None:
        from core import views

        path = f"/courses/{self.family.slug}/2026/leaderboard/77"
        cached = self.client.get(path)
        views._anonymous_404_memo = None
        response = self.client.get(path, HTTP_COOKIE="theme=dark")  # a cookie skips the memo
        self.assertEqual(cached.status_code, 404)
        self.assertEqual(cached.content, response.content)


@override_settings(ANONYMOUS_LEADERBOARD_RATE=(5, 60))
class AnonymousLeaderboardRateLimitTests(LeaderboardFixture):
    def test_client_over_the_limit_gets_429_with_retry_after(self) -> None:
        statuses = [self.client.get(self.breakdown, **VIEWER).status_code for _ in range(6)]
        self.assertEqual(statuses[:5], [200] * 5)
        self.assertEqual(statuses[5], 429)
        refused = self.client.get(self.breakdown, **VIEWER)
        self.assertEqual(refused.status_code, 429)
        self.assertGreaterEqual(int(refused["Retry-After"]), 1)
        self.assertLessEqual(int(refused["Retry-After"]), 61)
        self.assertEqual(refused["Cache-Control"], "no-store")
        # The access log labels the refusal (intake 14588913).
        self.assertEqual(refused.wsgi_request.META.get(PAGE_CACHE_ENVIRON_KEY), "limited")
        # Another visitor (a different viewer hop) has its own budget.
        other: dict[str, Any] = {"HTTP_X_FORWARDED_FOR": "192.0.2.44, 198.51.100.20"}
        self.assertEqual(self.client.get(self.breakdown, **other).status_code, 200)

    def test_a_refused_browser_gets_the_site_error_page(self) -> None:
        from core import views

        views._too_many_requests_memo = None
        browser: dict[str, Any] = {**VIEWER, "HTTP_ACCEPT": "text/html,application/xhtml+xml"}
        for _ in range(5):
            self.client.get(self.breakdown, **browser)
        refused = self.client.get(self.breakdown, **browser)
        self.assertEqual(refused.status_code, 429)
        self.assertEqual(refused["Content-Type"], "text/html; charset=utf-8")
        self.assertGreaterEqual(int(refused["Retry-After"]), 1)
        self.assertEqual(refused["Cache-Control"], "no-store")
        body = refused.content.decode()
        # The shared text page in the site shell, like the page-not-found page.
        self.assertIn("<title>Too many requests — DataTalks.Club</title>", body)
        self.assertRegex(body, r'<h1\s+id="text-page-heading"\s*>\s*Too many requests\s*</h1>')
        self.assertIn('id="site-navigation-links"', body)
        self.assertIn('class="site-footer"', body)
        self.assertIn(f'href="{reverse("home")}"', body)
        self.assertIn(">Return home</a>", body)
        self.assertNotIn('rel="canonical"', body)
        for token in ("{%", "%}", "{{", "}}"):
            self.assertNotIn(token, body)
        # The page is rendered once per process: the next refusal costs no
        # database statement and no template render.
        from unittest.mock import patch

        with (
            CaptureQueriesContext(connection) as queries,
            patch("core.views.render_to_string") as render,
        ):
            again = self.client.get(self.breakdown, **browser)
        render.assert_not_called()
        self.assertEqual(again.status_code, 429)
        self.assertEqual(len(queries), 0)
        self.assertEqual(again.content, refused.content)

    def test_a_refused_client_that_asks_for_no_html_keeps_the_plain_reply(self) -> None:
        for _ in range(5):
            self.client.get(self.breakdown, **VIEWER)
        api: dict[str, Any] = {**VIEWER, "HTTP_ACCEPT": "application/json"}
        for headers in (VIEWER, api):
            refused = self.client.get(self.breakdown, **headers)
            self.assertEqual(refused.status_code, 429)
            self.assertEqual(refused["Content-Type"], "text/plain; charset=utf-8")
            self.assertEqual(refused.content, b"Too many requests. Please slow down.\n")

    def test_a_failed_page_render_falls_back_to_the_plain_reply(self) -> None:
        from unittest.mock import patch

        browser: dict[str, Any] = {**VIEWER, "HTTP_ACCEPT": "text/html"}
        for _ in range(5):
            self.client.get(self.breakdown, **browser)
        with (
            patch("core.views.too_many_requests_body", side_effect=RuntimeError("boom")),
            self.assertLogs("core.anonymous_rate_limit", level="WARNING"),
        ):
            refused = self.client.get(self.breakdown, **browser)
        self.assertEqual(refused.status_code, 429)
        self.assertEqual(refused["Content-Type"], "text/plain; charset=utf-8")

    def test_a_refused_path_no_route_serves_is_labelled_limited_too(self) -> None:
        """Intake 14588913: every 429 is logged ``pcache=limited``, routed or not."""
        slashless = self.breakdown.rstrip("/")
        for _ in range(5):
            self.client.get(slashless, **VIEWER)
        refused = self.client.get(slashless, **VIEWER)
        self.assertEqual(refused.status_code, 429)
        self.assertEqual(refused.wsgi_request.META.get(PAGE_CACHE_ENVIRON_KEY), "limited")

    def test_signed_in_learner_is_never_limited(self) -> None:
        self.client.force_login(self.learner)
        leaderboard = reverse(
            "cohort_leaderboard",
            kwargs={"course_slug": self.family.slug, "cohort_identifier": self.cohort.identifier},
        )
        for _ in range(8):
            self.assertEqual(self.client.get(leaderboard, **VIEWER).status_code, 200)
            self.assertEqual(self.client.get(self.breakdown, **VIEWER).status_code, 200)

    def test_other_paths_are_never_counted(self) -> None:
        for _ in range(8):
            self.assertNotEqual(self.client.get("/sponsors", **VIEWER).status_code, 429)


@override_settings(ANONYMOUS_LEADERBOARD_RATE=(1000, 60), ANONYMOUS_LEADERBOARD_ENTRY_RATE=(3, 10))
class LeaderboardEntryRouteBudgetTests(LeaderboardFixture):
    """One budget for the whole breakdown route, whatever the address (intake 2a615bbd)."""

    def setUp(self) -> None:
        super().setUp()
        from functools import partial
        from unittest.mock import patch

        from core.anonymous_rate_limit import admit_request

        # Keep the HTTP assertions within one fixed rate-limit window.
        self.enterContext(
            patch(
                "core.anonymous_rate_limit.admit_request",
                side_effect=partial(admit_request, now=1001.0),
            )
        )

    def _viewer(self, n: int) -> dict[str, Any]:
        # A different visitor each time, and behind CloudFront only the edge hop.
        return {"HTTP_X_FORWARDED_FOR": f"198.51.100.{n}"}

    def test_route_budget_holds_across_client_addresses(self) -> None:
        statuses = [
            self.client.get(self.breakdown, **self._viewer(n)).status_code for n in range(5)
        ]
        self.assertEqual(statuses, [200, 200, 200, 429, 429])
        refused = self.client.get(self.breakdown, HTTP_CLOUDFRONT_VIEWER_ADDRESS="203.0.113.9:443")
        self.assertEqual(refused.status_code, 429)
        self.assertGreaterEqual(int(refused["Retry-After"]), 1)
        self.assertLessEqual(int(refused["Retry-After"]), 11)
        self.assertEqual(refused["Cache-Control"], "no-store")
        self.assertEqual(refused.wsgi_request.META.get(PAGE_CACHE_ENVIRON_KEY), "limited")

    def test_window_resets(self) -> None:
        from core.anonymous_rate_limit import admit_entry

        self.assertEqual([admit_entry(now=1000.0) for _ in range(3)], [None, None, None])
        self.assertEqual(admit_entry(now=1005.0), 6)
        self.assertIsNone(admit_entry(now=1010.0))

    def test_leaderboard_and_other_paths_do_not_spend_the_entry_budget(self) -> None:
        leaderboard = reverse(
            "cohort_leaderboard",
            kwargs={"course_slug": self.family.slug, "cohort_identifier": self.cohort.identifier},
        )
        for n in range(6):
            self.assertEqual(self.client.get(leaderboard, **self._viewer(n)).status_code, 200)
        self.assertEqual(self.client.get(self.breakdown, **VIEWER).status_code, 200)

    def test_signed_in_members_are_never_limited(self) -> None:
        for n in range(4):
            self.client.get(self.breakdown, **self._viewer(n))
        self.assertEqual(self.client.get(self.breakdown, **VIEWER).status_code, 429)
        self.client.force_login(self.learner)
        for n in range(8):
            self.assertEqual(self.client.get(self.breakdown, **self._viewer(n)).status_code, 200)

    def test_cache_outage_admits(self) -> None:
        from unittest import mock

        from django.core.cache import caches
        from redis.exceptions import ConnectionError as RedisConnectionError

        backend = caches["default"]
        with mock.patch.object(backend, "add", side_effect=RedisConnectionError("down")):
            statuses = [
                self.client.get(self.breakdown, **self._viewer(n)).status_code for n in range(6)
            ]
        self.assertEqual(statuses, [200] * 6)


class ClientIdentityTests(SimpleTestCase):
    def _source(self, **meta: str) -> tuple[str, str]:
        from core.anonymous_rate_limit import client_identity

        request = RequestFactory().get("/courses/x/2026/leaderboard/1/")
        request.META.update(meta)
        return client_identity(request), request.META["dtc.vip"]

    def test_cloudfront_viewer_address_wins_and_ignores_the_port(self) -> None:
        first, source = self._source(
            HTTP_CLOUDFRONT_VIEWER_ADDRESS="203.0.113.7:51234",
            HTTP_X_FORWARDED_FOR="198.51.100.1",
        )
        second, _ = self._source(HTTP_CLOUDFRONT_VIEWER_ADDRESS="203.0.113.7:40000")
        self.assertEqual(source, "cfva")
        self.assertEqual(first, second)
        ipv6, _ = self._source(HTTP_CLOUDFRONT_VIEWER_ADDRESS="2001:db8::7:443")
        self.assertEqual(ipv6, self._source(HTTP_CLOUDFRONT_VIEWER_ADDRESS="2001:db8::7:80")[0])

    def test_forwarded_for_fallbacks(self) -> None:
        self.assertEqual(self._source(HTTP_X_FORWARDED_FOR="203.0.113.7, 198.51.100.1")[1], "xff2")
        self.assertEqual(self._source(HTTP_X_FORWARDED_FOR="198.51.100.1")[1], "xff1")
        self.assertEqual(self._source()[1], "remote")


class NotFoundWarmupTests(TestCase):
    def test_worker_warmup_primes_the_anonymous_404_body(self) -> None:
        from core import views

        views._anonymous_404_memo = None
        self.addCleanup(setattr, views, "_anonymous_404_memo", None)
        with override_settings(ALLOWED_HOSTS=[".example.invalid", "testserver"]):
            views.warm_not_found()
        self.assertIsNotNone(views._anonymous_404_memo)


class LeaderboardEntryDefaultBudgetTests(SimpleTestCase):
    """The production default admits at most 120 anonymous breakdowns an hour.

    10 Dec 2026: at 4 per minute the route admitted 99-154 an hour, only 34%
    below the quiet 05Z hour of 9 Dec (210); a harvester asking 6 a minute
    for an hour now gets 120 (intake 2a615bbd).
    """

    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)

    def test_harvester_hour_is_capped_at_120(self) -> None:
        from core.anonymous_rate_limit import (
            DEFAULT_ENTRY_LIMIT,
            DEFAULT_ENTRY_WINDOW_SECONDS,
            admit_entry,
        )

        self.assertEqual((DEFAULT_ENTRY_LIMIT, DEFAULT_ENTRY_WINDOW_SECONDS), (2, 60))
        with override_settings(
            ANONYMOUS_LEADERBOARD_ENTRY_RATE=(DEFAULT_ENTRY_LIMIT, DEFAULT_ENTRY_WINDOW_SECONDS)
        ):
            start = 3_600_000.0
            admitted = sum(admit_entry(now=start + second) is None for second in range(0, 3600, 10))
        self.assertEqual(admitted, 120)
