"""Stale-while-refresh at origin (intake 60469e10).

After the family-scoped generations (intake 78b03d11) every remaining miss is
a synchronous render in a Gunicorn worker: the first visitor after each write
pays the full render.  Now a stored page younger than
``STALE_WHILE_REFRESH_SECONDS`` (10 minutes, stated here and pinned below) is
served past its invalidation with ``X-Page-Cache: STALE`` while one re-render
is queued for the worker container; the next request after the worker's
re-render is a fresh hit.  Pages whose bytes decide the visitor's next action
or branch on a moment in time (``STALE_SYNC_ONLY_VIEWS``) keep rendering
synchronously.
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.core.cache import caches
from django.http import HttpResponse
from django.test import TestCase, override_settings
from django.utils import timezone

from content import catalogue
from content.tests.test_public_page_query_budgets import _drop_process_caches
from core import page_cache, public_page_refresh
from core.access_log_context import PAGE_CACHE_ENVIRON_KEY
from core.page_cache import (
    CACHEABLE_VIEWS,
    STALE_SYNC_ONLY_VIEWS,
    STALE_WHILE_REFRESH_SECONDS,
    invalidate_anonymous_page_cache,
    queue_stale_refresh,
    read_stale_pending,
    reset_page_cache_state,
)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class StaleWhileRefreshTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def test_staleness_bound_is_ten_minutes(self) -> None:
        # The bound an edit may take to reach every reader even if the worker
        # never runs; the worker normally refreshes within a tick (~15 s).
        self.assertEqual(STALE_WHILE_REFRESH_SECONDS, 600)

    def test_generation_bump_serves_stale_once_and_worker_restores_a_fresh_hit(self) -> None:
        from community_base.content_sync.models import (
            ContentSource as EngineContentSource,
        )

        from content.models import SyncedDocument

        before = self.client.get("/blog")
        self.assertEqual(before.status_code, 200)
        self.assertNotIn("X-Page-Cache", before.headers)
        self.assertNotContains(before, "Fast pages cache probe", status_code=200)

        source = EngineContentSource.objects.get(slug=catalogue.EDITORIAL_SOURCE_SLUG)
        template = (
            SyncedDocument.objects.filter(source=source, content_kind="article", is_published=True)
            .values_list("record", flat=True)
            .first()
        )
        self.assertIsInstance(template, dict)
        assert isinstance(template, dict)
        probe_record = {
            **template,
            "slug": "zzz-stale-refresh-probe",
            "title": "Stale refresh probe",
            "public_path": "/blog/zzz-stale-refresh-probe.html",
        }
        try:
            with self.captureOnCommitCallbacks(execute=True):
                SyncedDocument.objects.create(
                    source=source,
                    content_kind="article",
                    stable_key="zzz-stale-refresh-probe",
                    slug="zzz-stale-refresh-probe",
                    title="Stale refresh probe",
                    summary="A probe, published.",
                    public_path="/blog/zzz-stale-refresh-probe.html",
                    source_path="probe/article.md",
                    checksum="1" * 64,
                    record=probe_record,
                    is_published=True,
                )
            # The write orphaned the stored page, but the entry is seconds
            # old: the stored bytes are served stale instead of a render.
            stale = self.client.get("/blog")
            self.assertEqual(stale.headers.get("X-Page-Cache"), "STALE")
            self.assertEqual(stale.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "stale")
            self.assertEqual(stale.content, before.content)
            self.assertNotContains(stale, "Stale refresh probe", status_code=200)
            self.assertEqual(
                stale.headers.get("Cache-Control"), before.headers.get("Cache-Control")
            )
            # One deduplicated re-render is queued, keyed by the lookup key.
            queued = read_stale_pending()
            self.assertEqual(len(queued), 1)
            self.assertEqual(queued[0]["path"], "/blog")
            # A second stale hit reuses the queued re-render (single-flight).
            again = self.client.get("/blog")
            self.assertEqual(again.headers.get("X-Page-Cache"), "STALE")
            self.assertEqual(len(read_stale_pending()), 1)
            # The worker's drain re-renders the page ...
            refreshed = public_page_refresh.refresh_stale_pending()
            self.assertEqual(refreshed.refreshed, 1)
            self.assertEqual(refreshed.failed, 0)
            self.assertEqual(read_stale_pending(), [])
            # ... so the next request is a fresh hit with the new bytes.
            after = self.client.get("/blog")
            self.assertEqual(after.headers.get("X-Page-Cache"), "HIT")
            self.assertContains(after, "Stale refresh probe", status_code=200)
        finally:
            SyncedDocument.objects.filter(stable_key="zzz-stale-refresh-probe").delete()

    def test_stale_entry_past_the_bound_renders_synchronously(self) -> None:
        before = self.client.get("/blog")
        self.assertEqual(before.status_code, 200)
        self.assertNotIn("X-Page-Cache", before.headers)
        invalidate_anonymous_page_cache(reason="stale-bound-probe")

        stale = self.client.get("/blog")
        self.assertEqual(stale.headers.get("X-Page-Cache"), "STALE")

        future = page_cache.time.time() + STALE_WHILE_REFRESH_SECONDS + 1
        with mock.patch.object(page_cache.time, "time", return_value=future):
            # Past the bound the entry is too old to serve: a synchronous
            # render, and no re-render is queued for it.
            synchronous = self.client.get("/blog")
            self.assertNotIn("X-Page-Cache", synchronous.headers)
            self.assertEqual(synchronous.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "miss")
            self.assertEqual(len(read_stale_pending()), 1)

    def test_count_mark_serves_stale_within_the_bound(self) -> None:
        from django.apps import apps

        from core.page_cache import COUNT_FRESHNESS_SECONDS

        first = self.client.get("/events")
        self.assertEqual(first.status_code, 200)
        self.assertNotIn("X-Page-Cache", first.headers)
        with self.captureOnCommitCallbacks(execute=True):
            page_cache._handle_model_write(sender=apps.get_model("events.eventregistration"))
        # Younger than the count freshness floor: still a hit.
        self.assertEqual(self.client.get("/events").headers.get("X-Page-Cache"), "HIT")
        past_floor = page_cache.time.time() + COUNT_FRESHNESS_SECONDS + 1
        with mock.patch.object(page_cache.time, "time", return_value=past_floor):
            stale = self.client.get("/events")
            self.assertEqual(stale.headers.get("X-Page-Cache"), "STALE")
            self.assertEqual(stale.content, first.content)
            self.assertEqual(len(read_stale_pending()), 1)
            refreshed = public_page_refresh.refresh_stale_pending()
            self.assertEqual(refreshed.refreshed, 1)
        after = self.client.get("/events")
        self.assertEqual(after.headers.get("X-Page-Cache"), "HIT")

    def test_family_and_dependency_mismatches_serve_stale(self) -> None:
        body = HttpResponse("<p>stale probe</p>")
        page_cache.store_response("stale-family-probe", body, families=("events",))
        invalidate_anonymous_page_cache(reason="stale-probe", family="events")
        stale = page_cache.cached_response(
            "stale-family-probe", families=("events",), view_path="core.views.home"
        )
        self.assertIsNotNone(stale)
        assert stale is not None
        self.assertEqual(stale.headers.get("X-Page-Cache"), "STALE")
        self.assertEqual(stale.content, b"<p>stale probe</p>")

        caches["default"].set("stale-dep-probe", "v1")
        page_cache.store_response("stale-dep-probe", body, dependencies={"stale-dep-probe": "v1"})
        caches["default"].set("stale-dep-probe", "v2")
        stale = page_cache.cached_response("stale-dep-probe", view_path="core.views.home")
        self.assertIsNotNone(stale)
        assert stale is not None
        self.assertEqual(stale.headers.get("X-Page-Cache"), "STALE")
        self.assertEqual(stale.content, b"<p>stale probe</p>")

    def test_entry_without_a_stored_time_never_serves_stale(self) -> None:
        page_cache.store_response("stale-timeless-probe", HttpResponse("<p>probe</p>"))
        backend = page_cache._backend()
        entry = backend.get("stale-timeless-probe")
        self.assertIsInstance(entry, dict)
        assert isinstance(entry, dict)
        del entry["stored_at"]
        backend.set("stale-timeless-probe", entry, 600)
        invalidate_anonymous_page_cache(reason="stale-probe")
        self.assertIsNone(
            page_cache.cached_response("stale-timeless-probe", view_path="core.views.home")
        )

    def test_sync_only_views_are_cacheable_pages_that_render_synchronously(self) -> None:
        # AC2: registration state and homework deadlines keep synchronous
        # re-renders; this test lists every view the exclusion covers.
        self.assertTrue(STALE_SYNC_ONLY_VIEWS)
        self.assertLessEqual(STALE_SYNC_ONLY_VIEWS, CACHEABLE_VIEWS)
        for view_path in sorted(STALE_SYNC_ONLY_VIEWS):
            with self.subTest(view=view_path):
                reset_page_cache_state()
                page_cache.store_response("stale-sync-probe", HttpResponse("<p>probe</p>"))
                invalidate_anonymous_page_cache(reason="stale-probe")
                self.assertIsNone(
                    page_cache.cached_response("stale-sync-probe", view_path=view_path)
                )
        reset_page_cache_state()
        page_cache.store_response("stale-sync-probe", HttpResponse("<p>probe</p>"))
        invalidate_anonymous_page_cache(reason="stale-probe")
        control = page_cache.cached_response("stale-sync-probe", view_path="core.views.home")
        self.assertIsNotNone(control)
        assert control is not None
        self.assertEqual(control.headers.get("X-Page-Cache"), "STALE")

    def test_event_detail_renders_synchronously_after_a_write(self) -> None:
        import uuid

        from community_base.events.models import Event

        from content.tests.test_public_page_query_budgets import _drop_process_caches

        with self.captureOnCommitCallbacks(execute=True):
            event = Event.objects.create(
                content_id=uuid.uuid4(),
                public_id=9700 + Event.objects.count(),
                slug="stale-refresh-event",
                title="Stale Refresh Event",
                status="upcoming",
                start_datetime=timezone.now() + timedelta(days=30),
                end_datetime=timezone.now() + timedelta(days=30, hours=2),
            )
        _drop_process_caches()
        path = f"/events/{event.public_id}/{event.slug}"
        try:
            first = self.client.get(path)
            self.assertEqual(first.status_code, 200, path)
            self.assertNotIn("X-Page-Cache", first.headers, path)
            invalidate_anonymous_page_cache(reason="stale-probe")
            # Registration state decides the signup call-to-action: no stale
            # copy, a synchronous render, and nothing queued for the worker.
            synchronous = self.client.get(path)
            self.assertEqual(synchronous.status_code, 200, path)
            self.assertNotIn("X-Page-Cache", synchronous.headers, path)
            self.assertEqual(synchronous.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "miss", path)
            self.assertEqual(read_stale_pending(), [])
            # The synchronous render stored a fresh entry again.
            self.assertEqual(self.client.get(path).headers.get("X-Page-Cache"), "HIT", path)
        finally:
            event.delete()

    def test_homework_page_renders_synchronously_after_a_write(self) -> None:
        from django.urls import reverse

        from courses.models import Homework
        from test_support.course_catalog import make_cohort, make_family

        family = make_family("stale-hw-family", "Stale Hw Family")
        cohort = make_cohort(family, 2026, homework_count=1)
        # The helper dates the homework in 2026; a past due date caps the
        # entry TTL at zero (never stored), so move it into the future.
        Homework.objects.filter(course=cohort).update(due_date=timezone.now() + timedelta(days=7))
        path = reverse(
            "cohort_homework",
            kwargs={
                "course_slug": family.slug,
                "cohort_identifier": cohort.identifier,
                "homework_slug": f"{cohort.slug}-hw1",
            },
        )
        first = self.client.get(path)
        self.assertEqual(first.status_code, 200, path)
        self.assertNotIn("X-Page-Cache", first.headers, path)
        invalidate_anonymous_page_cache(reason="stale-probe")
        # The deadline notice branches server-side: no stale copy.
        synchronous = self.client.get(path)
        self.assertEqual(synchronous.status_code, 200, path)
        self.assertNotIn("X-Page-Cache", synchronous.headers, path)
        self.assertEqual(read_stale_pending(), [])
        self.assertEqual(self.client.get(path).headers.get("X-Page-Cache"), "HIT", path)

    def test_unrefreshable_stale_page_is_dropped_after_retries(self) -> None:
        self.assertTrue(queue_stale_refresh("stale-404-probe", "/no-such-page-here"))
        first = public_page_refresh.refresh_stale_pending()
        self.assertEqual((first.refreshed, first.failed), (0, 0))
        self.assertEqual(first.pending, 1)
        second = public_page_refresh.refresh_stale_pending()
        self.assertEqual((second.refreshed, second.failed), (0, 0))
        self.assertEqual(second.pending, 1)
        # A page that will not store (a 404) must not be re-rendered forever.
        third = public_page_refresh.refresh_stale_pending()
        self.assertEqual((third.refreshed, third.failed), (0, 1))
        self.assertEqual(read_stale_pending(), [])

    def test_refresh_once_drains_the_stale_queue_without_an_age_refresh(self) -> None:
        before = self.client.get("/blog")
        self.assertNotIn("X-Page-Cache", before.headers)
        self.assertTrue(public_page_refresh.refresh_once().refreshed)
        invalidate_anonymous_page_cache(reason="stale-probe")
        stale = self.client.get("/blog")
        self.assertEqual(stale.headers.get("X-Page-Cache"), "STALE")
        self.assertEqual(len(read_stale_pending()), 1)
        # The age refresh is not due again, but the tick still takes the claim
        # and drains the stale queue: this is the worker-loop path.
        with mock.patch.object(public_page_refresh, "refresh_due", return_value=""):
            tick = public_page_refresh.refresh_once()
        self.assertFalse(tick.refreshed)
        self.assertEqual(tick.stale_refreshed, 1)
        self.assertEqual(tick.stale_failed, 0)
        self.assertEqual(self.client.get("/blog").headers.get("X-Page-Cache"), "HIT")
