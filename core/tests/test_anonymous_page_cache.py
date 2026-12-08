"""Anonymous-only full-page cache (intake fast-pages, AC2).

Public pages must stay fast for logged-out readers without ever serving one
viewer's bytes to another: the first anonymous ``GET`` renders normally and
the second one is served from the shared page cache with two cache-table
reads (generation token + page entry) and no template render, while
logged-in requests bypass lookup and store alike and keep their ``private,
no-store`` directives.  Any database write bumps the shared generation once
it commits, so content published between two requests is visible on the
next one.
"""

from __future__ import annotations

import pathlib
from typing import Any

from django.contrib.auth import get_user_model
from django.db import connection
from django.http import HttpResponse
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from content import catalogue
from content.tests.test_public_page_query_budgets import _drop_process_caches, _key_pages
from core import migrations as core_migrations
from core.page_cache import (
    CACHEABLE_VIEWS,
    cache_generation,
    cached_response,
    reset_page_cache_state,
    store_response,
)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class AnonymousPageCacheTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _miss_then_hit(self, path: str) -> tuple[Any, Any]:
        first = self.client.get(path)
        self.assertEqual(first.status_code, 200, path)
        self.assertNotIn("X-Page-Cache", first.headers, path)
        with CaptureQueriesContext(connection) as captured:
            second = self.client.get(path)
        self.assertEqual(second.status_code, 200, path)
        self.assertEqual(second.headers.get("X-Page-Cache"), "HIT", path)
        # A hit reads the shared generation token and the page entry from the
        # cache table and nothing else: the cap proves no page-level query
        # (stamps, catalogue, events) runs on the served path.
        self.assertLessEqual(len(captured), 2, f"{path} hit spent {len(captured)} queries")
        return first, second

    def test_key_pages_serve_the_second_anonymous_hit_from_two_cache_reads(self) -> None:
        for _key, path in _key_pages():
            with self.subTest(page=path):
                first, second = self._miss_then_hit(path)
                self.assertEqual(second.content, first.content, path)
                self.assertEqual(
                    second.headers.get("Cache-Control"),
                    first.headers.get("Cache-Control"),
                    path,
                )
                self.assertIn("Cookie", second.headers.get("Vary", ""), path)

    def test_store_preserves_cache_vary_and_rejects_vetoed_headers(self) -> None:
        for headers in (
            {"Set-Cookie": "opaque=value; Secure"},
            {"Vary": "Accept-Language"},
            {"Vary": "*"},
            {"Cache-Control": "private"},
            {"Cache-Control": "no-store"},
            {"Cache-Control": "no-cache"},
        ):
            with self.subTest(headers=headers):
                store_response("eligible", HttpResponse("", headers=headers))
                self.assertIsNone(cached_response("eligible"))

        store_response("eligible", HttpResponse("", headers={"Vary": "Cookie, Authorization"}))
        response = cached_response("eligible")
        self.assertIsNotNone(response)
        assert response is not None
        self.assertEqual(response["Vary"], "Cookie, Authorization")

    def test_shared_backend_table_names_agree(self) -> None:
        """The settings alias, the module constant and the migration are one table."""

        from django.conf import settings

        from core.page_cache import PAGE_CACHE_TABLE

        caches_setting: dict[str, Any] = settings.CACHES
        self.assertEqual(caches_setting["anonymous_pages"]["LOCATION"], PAGE_CACHE_TABLE)
        migration_source = (
            pathlib.Path(core_migrations.__file__).parent / "0011_anonymous_page_cache_table.py"
        ).read_text()
        self.assertIn(f'TABLE_NAME = "{PAGE_CACHE_TABLE}"', migration_source)

    def test_every_key_page_view_is_cache_eligible(self) -> None:
        for _budget_key, path in _key_pages():
            with self.subTest(page=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200, path)
                match = response.wsgi_request.resolver_match
                self.assertIsNotNone(match, path)
                assert match is not None
                func = match.func
                view_class = getattr(func, "view_class", None)
                if view_class is not None:
                    view_path = f"{view_class.__module__}.{view_class.__name__}"
                else:
                    view_path = f"{func.__module__}.{func.__name__}"
                self.assertIn(view_path, CACHEABLE_VIEWS, path)

    def test_logged_in_requests_neither_hit_nor_store(self) -> None:
        member = get_user_model().objects.create_user(
            username="page-cache-member@example.invalid",
            email="page-cache-member@example.invalid",
        )
        self.client.force_login(member)
        for path in ("/blog", "/"):
            with self.subTest(page=path):
                first = self.client.get(path)
                self.assertEqual(first.status_code, 200, path)
                self.assertNotIn("X-Page-Cache", first.headers, path)
                second = self.client.get(path)
                self.assertEqual(second.status_code, 200, path)
                self.assertNotIn("X-Page-Cache", second.headers, path)
                directives = {
                    directive.strip().casefold()
                    for directive in second.headers.get("Cache-Control", "").split(",")
                }
                self.assertTrue({"private", "no-store"}.issubset(directives), path)
        # A logged-in render must not prime the anonymous cache either.
        self.client.logout()
        response = self.client.get("/blog")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("X-Page-Cache", response.headers)

    def test_unknown_cookie_bypasses_but_preference_and_analytics_cookies_hit(self) -> None:
        self._miss_then_hit("/blog")
        preference = self.client_class()
        preference.cookies.load({"browser_timezone": "Europe/Berlin"})
        hit = preference.get("/blog")
        self.assertEqual(hit.headers.get("X-Page-Cache"), "HIT")
        analytics = self.client_class()
        analytics.cookies.load(
            {
                "_ga": "GA1.2.123456.789",
                "_ga_XYZ123": "GS1.1.1",
                "_gid": "GA1.2.987654.321",
                "_gcl_au": "1.1.111.222",
            }
        )
        analytics_hit = analytics.get("/blog")
        self.assertEqual(analytics_hit.headers.get("X-Page-Cache"), "HIT")
        csrf_only = self.client_class()
        csrf_only.cookies.load({"csrftoken": "opaque-csrf-token"})
        csrf_hit = csrf_only.get("/blog")
        self.assertEqual(csrf_hit.headers.get("X-Page-Cache"), "HIT")
        stranger = self.client_class()
        stranger.cookies.load({"someone_elses_state": "1"})
        miss = stranger.get("/blog")
        self.assertEqual(miss.status_code, 200)
        self.assertNotIn("X-Page-Cache", miss.headers)

    def test_search_query_is_never_cached(self) -> None:
        for _ in range(2):
            response = self.client.get("/wiki/search", {"q": "launch"})
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("X-Page-Cache", response.headers)

    def test_player_cue_query_shares_the_canonical_entry_but_marketing_query_bypasses(
        self,
    ) -> None:
        """Every ``?t=`` cue is served the canonical page; other queries bypass.

        The player reads ``?t=`` from the address (intake 2a3f03c4), so the
        server bytes are the same for every cue and a crawler walking each
        chapter link of an episode costs one render, not one per second.
        """

        podcasts = catalogue.podcasts()
        self.assertTrue(podcasts)
        episode_path = podcasts[0]["public_path"]
        transcript_path = next(
            (
                f"{episode['public_path']}/transcript"
                for episode in podcasts
                if episode.get("has_transcript") or "transcript" in episode
            ),
            None,
        )
        canonical_paths = [episode_path]
        if transcript_path is not None:
            probe = self.client.get(transcript_path)
            if probe.status_code == 200:
                canonical_paths.append(transcript_path)
                reset_page_cache_state()
        for path in canonical_paths:
            with self.subTest(path=path):
                first = self.client.get(f"{path}?t=95")
                self.assertEqual(first.status_code, 200, path)
                self.assertNotIn("X-Page-Cache", first.headers, path)
                for cued in (path, f"{path}?t=95", f"{path}?t=600", f"{path}?t=x"):
                    again = self.client.get(cued)
                    self.assertEqual(again.headers.get("X-Page-Cache"), "HIT", cued)
                    self.assertEqual(again.content, first.content, cued)
        for path in (f"{episode_path}?utm_source=test", f"{episode_path}?t=95&utm_source=test"):
            with self.subTest(path=path):
                for _ in range(2):
                    response = self.client.get(path)
                    self.assertEqual(response.status_code, 200, path)
                    self.assertNotIn("X-Page-Cache", response.headers, path)

    def test_uncacheable_statuses_are_never_stored(self) -> None:
        response = self.client.get("/no-such-page-here")
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("X-Page-Cache", response.headers)
        again = self.client.get("/no-such-page-here")
        self.assertEqual(again.status_code, 404)
        self.assertNotIn("X-Page-Cache", again.headers)

    def test_out_of_range_pagination_is_never_stored(self) -> None:
        for path in ("/blog?page=99", "/events/past?page=99"):
            with self.subTest(page=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 404, path)
                self.assertNotIn("X-Page-Cache", response.headers)
                again = self.client.get(path)
                self.assertEqual(again.status_code, 404, path)
                self.assertNotIn("X-Page-Cache", again.headers)

    def test_a_published_write_between_requests_is_visible_next(self) -> None:
        from community_base.content_sync.models import (
            ContentSource as EngineContentSource,
        )

        from content.models import SyncedDocument

        before = self.client.get("/blog")
        self.assertEqual(before.status_code, 200)
        self.assertNotContains(before, "Fast pages cache probe", status_code=200)
        generation = cache_generation()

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
            "slug": "zzz-fast-pages-cache-probe",
            "title": "Fast pages cache probe",
            "public_path": "/blog/zzz-fast-pages-cache-probe.html",
        }
        # The invalidation waits for the write to commit (transaction.on_commit),
        # so the test replays the commit through the capture helper.
        with self.captureOnCommitCallbacks(execute=True):
            SyncedDocument.objects.create(
                source=source,
                content_kind="article",
                stable_key="zzz-fast-pages-cache-probe",
                slug="zzz-fast-pages-cache-probe",
                title="Fast pages cache probe",
                summary="A probe, published.",
                public_path="/blog/zzz-fast-pages-cache-probe.html",
                source_path="probe/article.md",
                checksum="1" * 64,
                record=probe_record,
                is_published=True,
            )
        try:
            # The committed write orphaned the stored page, so the next
            # request re-renders and sees the probe instead of the stale bytes.
            self.assertIsNotNone(cache_generation())
            self.assertNotEqual(cache_generation(), generation)
            after = self.client.get("/blog")
            self.assertNotIn("X-Page-Cache", after.headers)
            self.assertContains(after, "Fast pages cache probe", status_code=200)
            third = self.client.get("/blog")
            self.assertEqual(third.headers.get("X-Page-Cache"), "HIT")
            self.assertContains(third, "Fast pages cache probe", status_code=200)
        finally:
            SyncedDocument.objects.filter(stable_key="zzz-fast-pages-cache-probe").delete()

    def test_user_and_session_writes_do_not_invalidate_anonymous_page_cache(self) -> None:
        self._miss_then_hit("/sponsors")
        generation_before = cache_generation()
        with self.captureOnCommitCallbacks(execute=True):
            user = get_user_model().objects.create_user(
                username="no-churn@example.invalid",
                email="no-churn@example.invalid",
            )
            user.first_name = "Updated"
            user.save(update_fields=["first_name"])
        self.assertEqual(cache_generation(), generation_before)
        after = self.client.get("/sponsors")
        self.assertEqual(after.headers.get("X-Page-Cache"), "HIT")

    def test_every_cache_exclusion_label_names_a_real_app_or_model(self) -> None:
        # A label that matches nothing is silently ignored and lets write
        # churn back in (7 Dec 2026: "community_base.jobintent" instead of
        # "cb_jobs.jobintent" orphaned every stored page every few seconds).
        from django.apps import apps

        from core.page_cache import (
            _COUNT_ONLY_CACHE_MODELS,
            _NON_PUBLIC_CACHE_APPS,
            _NON_PUBLIC_CACHE_MODELS,
        )

        app_labels = {config.label for config in apps.get_app_configs()}
        model_labels = {model._meta.label_lower for model in apps.get_models()}
        self.assertEqual(set(_NON_PUBLIC_CACHE_APPS) - app_labels, set())
        self.assertEqual(set(_NON_PUBLIC_CACHE_MODELS) - model_labels, set())
        self.assertEqual(set(_COUNT_ONLY_CACHE_MODELS) - model_labels, set())

    def test_background_job_writes_do_not_invalidate_anonymous_page_cache(self) -> None:
        from django.apps import apps

        from core.page_cache import _handle_model_write

        self._miss_then_hit("/sponsors")
        generation_before = cache_generation()
        with self.captureOnCommitCallbacks(execute=True):
            for label in ("cb_jobs.jobintent", "cb_mail.emaildelivery"):
                _handle_model_write(sender=apps.get_model(label))
        self.assertEqual(cache_generation(), generation_before)
        self.assertEqual(self.client.get("/sponsors").headers.get("X-Page-Cache"), "HIT")

    def test_count_only_writes_refresh_pages_after_the_freshness_floor(self) -> None:
        from unittest import mock

        from django.apps import apps

        from core import page_cache

        self._miss_then_hit("/events")
        generation_before = cache_generation()
        with self.captureOnCommitCallbacks(execute=True):
            page_cache._handle_model_write(sender=apps.get_model("events.eventregistration"))
        # A count write never bumps the generation, so a burst of registrations
        # cannot orphan every stored page at once ...
        self.assertEqual(cache_generation(), generation_before)
        # ... a page younger than the floor keeps serving ...
        self.assertEqual(self.client.get("/events").headers.get("X-Page-Cache"), "HIT")
        # ... and once it is older than the floor, the next read re-renders.
        later = page_cache.time.time() + page_cache.COUNT_FRESHNESS_SECONDS + 1
        with mock.patch.object(page_cache.time, "time", return_value=later):
            refreshed = self.client.get("/events")
            self.assertNotIn("X-Page-Cache", refreshed.headers)
            self.assertEqual(self.client.get("/events").headers.get("X-Page-Cache"), "HIT")

    def test_count_free_views_ignore_count_only_writes(self) -> None:
        from unittest import mock

        from django.apps import apps

        from core import page_cache

        for path in ("/sponsors", "/events/past", "/blog"):
            with self.subTest(page=path):
                self._miss_then_hit(path)
                with self.captureOnCommitCallbacks(execute=True):
                    page_cache._handle_model_write(
                        sender=apps.get_model("events.eventregistration")
                    )
                later = page_cache.time.time() + page_cache.COUNT_FRESHNESS_SECONDS + 1
                with mock.patch.object(page_cache.time, "time", return_value=later):
                    self.assertEqual(self.client.get(path).headers.get("X-Page-Cache"), "HIT")

    def test_learner_answers_and_operational_records_do_not_invalidate(self) -> None:
        from django.apps import apps

        from core.page_cache import _handle_model_write

        self._miss_then_hit("/sponsors")
        generation_before = cache_generation()
        with self.captureOnCommitCallbacks(execute=True):
            for label in (
                "courses.answer",
                "core.idempotencyrecord",
                "courses.peerreview",
                "cb_coursework.submission",
                "cb_coursework.projectsubmission",
                "cb_curriculum.enrollment",
                "cb_curriculum.courseenrollment",
                "courses.learnerprofile",
                "cb_content_sync.contentsource",
                "cb_content_sync.synclog",
                "cb_coursework.homeworkstatistics",
                "cb_coursework.projectstatistics",
                "content.podcastepisodepicture",
                "courses.homeworkstatistics",
                "courses.invitecode",
                "courses.projectstatistics",
                "events.eventfeedback",
            ):
                _handle_model_write(sender=apps.get_model(label))
        self.assertEqual(cache_generation(), generation_before)
        self.assertEqual(self.client.get("/sponsors").headers.get("X-Page-Cache"), "HIT")

    def test_invalidation_logs_triggering_model_label(self) -> None:
        from django.apps import apps

        from core.page_cache import _handle_model_write

        self._miss_then_hit("/sponsors")
        with (
            self.assertLogs("core.page_cache", level="INFO") as logs,
            self.captureOnCommitCallbacks(execute=True),
        ):
            _handle_model_write(sender=apps.get_model("content.synceddocument"))
        self.assertTrue(
            any(
                "anonymous_page_cache_invalidated model=content.synceddocument" in entry
                for entry in logs.output
            ),
            logs.output,
        )

    def test_count_free_views_are_cacheable_views(self) -> None:
        from core.page_cache import CACHEABLE_VIEWS, COUNT_FREE_VIEWS

        self.assertEqual(set(COUNT_FREE_VIEWS) - set(CACHEABLE_VIEWS), set())

    def test_a_new_release_never_serves_the_previous_release_pages(self) -> None:
        # A deploy writes nothing to the database, so the generation never
        # bumps; the release identity in the key is what keeps the new code
        # from serving templates rendered by the old one.
        with override_settings(SOURCE_SHA="a" * 40):
            self._miss_then_hit("/sponsors")
        with override_settings(SOURCE_SHA="b" * 40):
            fresh = self.client.get("/sponsors")
        self.assertEqual(fresh.status_code, 200)
        self.assertNotIn("X-Page-Cache", fresh.headers)

    def test_control_keys_sort_after_page_keys_for_database_cache_cull(self) -> None:
        from django.test import RequestFactory

        from core.page_cache import _COUNTS_CHANGED_KEY, _GENERATION_KEY, lookup_key

        request = RequestFactory().get("/")
        page_key = lookup_key(request)
        self.assertIsNotNone(page_key)
        assert page_key is not None
        self.assertLess(page_key, _GENERATION_KEY)
        self.assertLess(page_key, _COUNTS_CHANGED_KEY)

    def test_course_cohort_view_is_cacheable_and_count_sensitive(self) -> None:
        from django.test import RequestFactory

        from core.page_cache import CACHEABLE_VIEWS, COUNT_FREE_VIEWS, lookup_key

        self.assertIn("courses.views.course.course_view", CACHEABLE_VIEWS)
        self.assertNotIn("courses.views.course.course_view", COUNT_FREE_VIEWS)
        request = RequestFactory().get("/courses/de-zoomcamp/2027")
        key = lookup_key(request)
        self.assertIsNotNone(key)
        assert key is not None
        self.assertIn("courses.views.course.course_view", key)
