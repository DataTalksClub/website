"""The cohort page's series link is one of the cohort's shared public values.

Intake 8885c3d4 (10 Dec 2026): ``cohort_series_path`` ran its two statements
(the cohort's series binding and a published-event check) on every cohort
render, anonymous misses included.  It is now built with the rest of the
cohort's public values, so a warm render runs neither; an event or series
write (the events family) and a binding write (``CohortSignupEvents``, the
courses family) still change the link on the next render.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

from community_base.events.models import Event, EventSeries
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from core.page_cache import reset_page_cache_state
from core.public_page_refresh import refresh_stale_pending
from core.ttl_cache import clear_all_ttl_caches
from courses.management.commands.backfill_course_event_series import (
    backfill_course_event_series,
)
from courses.models import Cohort, Course
from event_registrants.models import CohortSignupEvents
from events.tests.test_course_event_series_backfill import _complete_event

#: A query string outside the cohort page's allowlist: the request skips the
#: anonymous page cache and renders, reading the shared values like a miss.
MISS = "?page-cache-miss=1"


def _series_statements(captured: CaptureQueriesContext) -> list[str]:
    return [
        query["sql"]
        for query in captured.captured_queries
        if "cohortsignupevents" in query["sql"]
        or ('FROM "events_event"' in query["sql"] and "event_series_id" in query["sql"])
    ]


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class CohortSeriesLinkSharedValueTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        reset_page_cache_state()
        self.addCleanup(reset_page_cache_state)
        cache.clear()
        clear_all_ttl_caches()
        course = Course.objects.create(slug="series-camp", title="Series Camp")
        self.cohort = Cohort.objects.create(
            course=course, identifier="2027", slug="series-camp-2027", title="2027"
        )
        self.event = _complete_event(
            content_id=uuid.uuid4(),
            public_id=97_001,
            slug="series-camp-2027-launch",
            title="Series Camp 2027 launch",
            start_datetime=timezone.now() + timedelta(days=3),
            status="upcoming",
        )
        backfill_course_event_series()
        self.event.refresh_from_db()
        self.series = self.event.event_series
        assert self.series is not None
        self.url = "/courses/series-camp/2027"
        self.link = f'href="/events/series/{self.series.slug}"'

    def _render(self) -> tuple[str, list[str]]:
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.url + MISS)
        self.assertEqual(response.status_code, 200)
        return response.content.decode(), _series_statements(captured)

    def test_a_warm_anonymous_render_runs_no_series_statement(self) -> None:
        first, cold = self._render()
        self.assertIn(self.link, first)
        self.assertEqual(len(cold), 1, cold)

        second, warm = self._render()

        self.assertIn(self.link, second)
        self.assertEqual(warm, [])

    def test_a_warm_signed_in_render_runs_no_series_statement(self) -> None:
        user = get_user_model().objects.create_user(
            username="series-reader", email="series-reader@example.invalid"
        )
        self.client.force_login(user)
        self._render()

        page, warm = self._render()

        self.assertIn(self.link, page)
        self.assertEqual(warm, [])

    def test_a_hidden_series_drops_the_link(self) -> None:
        self._render()
        self.series.visibility = "hidden"
        with self.captureOnCommitCallbacks(execute=True):
            self.series.save()

        # The write orphans the canonical entry: the next request is served
        # stale while the worker re-renders it (intake 60469e10).
        stale = self.client.get(self.url + MISS)
        self.assertEqual(stale.headers.get("X-Page-Cache"), "STALE")
        self.assertEqual(refresh_stale_pending().refreshed, 1)
        page, _ = self._render()

        self.assertNotIn(self.link, page)

    def test_an_unpublished_event_drops_the_link(self) -> None:
        self._render()
        self.event.status = "draft"
        with self.captureOnCommitCallbacks(execute=True):
            self.event.save()

        stale = self.client.get(self.url + MISS)
        self.assertEqual(stale.headers.get("X-Page-Cache"), "STALE")
        self.assertEqual(refresh_stale_pending().refreshed, 1)
        page, _ = self._render()

        self.assertNotIn(self.link, page)

    def test_a_new_series_binding_shows_on_the_next_render(self) -> None:
        page, _ = self._render()
        self.assertIn(self.link, page)
        binding = CohortSignupEvents.objects.get(cohort=self.cohort)
        binding.event_series = None
        with self.captureOnCommitCallbacks(execute=True):
            binding.save()
        stale = self.client.get(self.url + MISS)
        self.assertEqual(stale.headers.get("X-Page-Cache"), "STALE")
        self.assertEqual(refresh_stale_pending().refreshed, 1)
        page, _ = self._render()
        self.assertNotIn(self.link, page)

        other = EventSeries.objects.get(pk=self.series.pk)
        binding.event_series = other
        with self.captureOnCommitCallbacks(execute=True):
            binding.save()
        stale = self.client.get(self.url + MISS)
        self.assertEqual(stale.headers.get("X-Page-Cache"), "STALE")
        self.assertEqual(refresh_stale_pending().refreshed, 1)
        page, _ = self._render()

        self.assertIn(self.link, page)
        self.assertTrue(Event.objects.filter(event_series=other).exists())
