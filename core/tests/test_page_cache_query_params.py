"""Parameters a public view never reads do not split or bypass the page cache.

Intake 9da950e8: a third of anonymous origin traffic on public pages carried a
query string (campaign tags, click ids, unknown parameters) and every one of
those requests skipped the page cache for a full render.  A view listed in
``core.page_cache.QUERY_READ_KEYS`` now drops what it never reads, so a tagged
request is served the canonical page; a parameter the view does read still
reaches it and still changes the response.
"""

from __future__ import annotations

from django.conf import settings
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from content.tests.test_public_page_query_budgets import _drop_process_caches
from core.access_log_context import PAGE_CACHE_ENVIRON_KEY, QUERY_NAMES_ENVIRON_KEY
from core.page_cache import (
    CACHEABLE_VIEWS,
    PAGE_CACHE_TABLE,
    QUERY_READ_KEYS,
    addressed_query,
    reset_page_cache_state,
)

TRACKING = "utm_source=newsletter&utm_medium=email&gclid=abc123&fbclid=xyz789"
WRITE_PREFIXES = ("INSERT", "UPDATE", "DELETE")


def _writes_outside_page_cache(captured: CaptureQueriesContext) -> list[str]:
    return [
        query["sql"]
        for query in captured.captured_queries
        if query["sql"].lstrip().upper().startswith(WRITE_PREFIXES)
        and PAGE_CACHE_TABLE not in query["sql"]
    ]


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class IgnoredQueryParameterTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()
        self.addCleanup(reset_page_cache_state)

    def _assert_hit_without_session(self, path: str, canonical: bytes) -> None:
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        self.assertEqual(response.headers.get("X-Page-Cache"), "HIT", path)
        self.assertEqual(response.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "hit")
        self.assertEqual(response.content, canonical, path)
        self.assertLessEqual(len(captured), 2, f"{path} hit spent {len(captured)} queries")
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies, path)

    def test_tracking_parameters_are_served_the_canonical_page(self) -> None:
        for path in ("/sponsors", "/blog", "/podcast"):
            with self.subTest(path=path):
                canonical = self.client.get(path)
                self.assertEqual(canonical.status_code, 200, path)
                self._assert_hit_without_session(f"{path}?{TRACKING}", canonical.content)

    def test_unknown_parameter_renders_and_stores_the_canonical_page(self) -> None:
        """A cold request with an unknown parameter renders as if it had none.

        The bytes it stores are the canonical page's (no echo of the
        parameter), it writes nothing but the page-cache entry and sets no
        session, and the next plain request is a hit on what it stored.
        """

        with CaptureQueriesContext(connection) as captured:
            first = self.client.get("/sponsors?ref=partner-canary&foo=bar")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "miss")
        self.assertEqual(_writes_outside_page_cache(captured), [])
        self.assertNotIn(settings.SESSION_COOKIE_NAME, first.cookies)
        self.assertNotIn(b"partner-canary", first.content)
        # The access log still names what arrived.
        self.assertEqual(first.wsgi_request.META[QUERY_NAMES_ENVIRON_KEY], "foo,ref")
        self._assert_hit_without_session("/sponsors", first.content)

    def test_a_parameter_the_view_reads_still_varies_the_response(self) -> None:
        plain = self.client.get("/blog")
        past = self.client.get("/blog?page=2")
        self.assertEqual(plain.status_code, 200)
        self.assertEqual(past.status_code, 200)
        self.assertNotEqual(plain.content, past.content)
        # The selector keys its own entry; tracking around it shares that entry.
        self._assert_hit_without_session(f"/blog?{TRACKING}&page=2", past.content)
        self._assert_hit_without_session(f"/blog?{TRACKING}", plain.content)

    def test_read_keys_bypass_and_unlisted_views_stay_fail_closed(self) -> None:
        lesson = "courses.views.shared_course.shared_lesson_view"
        # ``?cohort=`` is read nowhere (intake fa3ac061): the bare lesson's entry.
        self.assertEqual(addressed_query(lesson, f"cohort=2025&{TRACKING}"), "")
        self.assertIsNone(
            addressed_query("courses.views.course.course_family_view", f"ref=abc&{TRACKING}")
        )
        self.assertEqual(addressed_query(lesson, TRACKING), "")
        self.assertIsNone(
            addressed_query("courses.views.course_leaderboard.leaderboard_view", "page=2")
        )
        self.assertIsNone(addressed_query("content.public_views.event_detail", "registered=email"))
        self.assertEqual(
            addressed_query("content.public_views.collection_hub", f"{TRACKING}&page=2"), "page=2"
        )
        # Not reviewed for ignorable parameters: any unlisted key bypasses.
        self.assertIsNone(addressed_query("content.public_views.wiki_hub", "utm_source=x"))
        self.assertIsNone(addressed_query("content.public_views.wiki_search", "q=x&utm_source=y"))
        # An over-long query is never canonicalised.
        self.assertIsNone(addressed_query("core.views.sponsors", "x=" + "a" * 2000))

    def test_every_query_tolerant_view_is_page_cacheable(self) -> None:
        self.assertLessEqual(set(QUERY_READ_KEYS), CACHEABLE_VIEWS)
