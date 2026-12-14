"""Per-release warm of the anonymous page cache (intake 2a3f03c4).

The warm renders long-tail public pages (shared lessons, podcast episodes and
transcripts, the previous release's stored pages) once per release so the
first anonymous visitor is served a stored page.  These tests pin that the
warmed entry is exactly the anonymous render, that one release is warmed
once, and that nothing per-user, credentialed or query/token-bearing is ever
addressed or stored.
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import override_settings

from content import catalogue
from content.tests.test_public_page_query_budgets import _drop_process_caches
from core import page_cache, page_cache_warm
from core.cache_backends import FailOpenRedisCache
from core.page_cache import reset_page_cache_state
from courses.tests.test_shared_course_routes import SharedWorldTestCase

_EMPTY = hashlib.sha256(b"").hexdigest()


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class PageCacheWarmTests(SharedWorldTestCase):
    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _episode_path(self) -> str:
        for record in catalogue.podcasts():
            path = str(record.get("public_path") or "").rstrip("/")
            if page_cache_warm._EPISODE_PATH.match(path):
                return path
        self.skipTest("reference data has no podcast episode")

    def test_warm_makes_the_first_anonymous_lesson_and_episode_visit_a_hit(self) -> None:
        result = page_cache_warm.warm_release()

        self.assertTrue(result.claimed)
        self.assertGreater(result.stored, 0)
        self.assertEqual(result.failed, 0)
        for path in ("/", self.lesson_url(), self._episode_path()):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers.get("X-Page-Cache"), "HIT")

    def test_warmed_entry_is_byte_identical_to_the_anonymous_render(self) -> None:
        organic = self.client.get(self.lesson_url())
        self.assertNotIn("X-Page-Cache", organic.headers)
        reset_page_cache_state()

        page_cache_warm.warm_release()
        served = self.client.get(self.lesson_url())

        self.assertEqual(served.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(served.content, organic.content)
        self.assertEqual(served.headers.get("Cache-Control"), organic.headers.get("Cache-Control"))

    def test_one_release_is_warmed_once_and_a_new_release_warms_again(self) -> None:
        with override_settings(SOURCE_SHA="a" * 40):
            self.assertTrue(page_cache_warm.warm_release().claimed)
            second = page_cache_warm.warm_release()
            self.assertFalse(second.claimed)
            self.assertEqual(second.stored, 0)
        with override_settings(SOURCE_SHA="b" * 40):
            self.assertTrue(page_cache_warm.warm_release().claimed)

    def test_disabled_page_cache_warms_nothing(self) -> None:
        with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=False):
            result = page_cache_warm.warm_release()
        self.assertFalse(result.claimed)
        self.assertEqual(result.candidates, 0)

    def test_candidates_are_canonical_query_free_public_paths(self) -> None:
        candidates = page_cache_warm.warm_candidates(page_cache.current_key_scope())

        self.assertIn(self.lesson_url(), candidates)
        self.assertIn(self._episode_path(), candidates)
        for path in candidates:
            with self.subTest(path=path):
                self.assertTrue(path.startswith("/"))
                self.assertNotIn("?", path)
                self.assertFalse(path.startswith("/events/registration"))
                self.assertFalse(path.startswith("/accounts"))

    def test_boot_candidates_leave_the_full_sitemap_to_the_edge_warm(self) -> None:
        # Intake 949f18e6: rendering every sitemap URL on every release took
        # 8-10 minutes; the boot warm keeps the homepage, lessons and episodes.
        sitemap = page_cache_warm.sitemap_paths()
        candidates = set(page_cache_warm.warm_candidates(page_cache.current_key_scope()))
        self.assertTrue(sitemap)
        expected = {"/", *page_cache_warm.lesson_paths(), *page_cache_warm.episode_paths()}
        self.assertEqual(candidates, expected)
        books = [path for path in sitemap if path.startswith("/books/")]
        self.assertTrue(books)
        self.assertFalse(candidates.intersection(books))

    def test_recent_paths_include_current_scope_and_take_turns_with_podcasts(self) -> None:
        episode = self._episode_path()
        lesson = self.lesson_url()
        backend = Mock(spec=FailOpenRedisCache)
        backend.recent_paths.return_value = ["/", lesson, episode, "/accounts/login/"]
        with (
            patch.object(page_cache, "_backend", return_value=backend),
            patch.object(page_cache_warm, "previous_release_paths", return_value=[lesson]),
            patch.object(page_cache_warm.time, "time", return_value=100_000),
        ):
            candidates = page_cache_warm.warm_candidates("current")

        backend.recent_paths.assert_called_once_with(page_cache.RECENT_PATHS_KEY, 13_600)
        self.assertEqual(candidates[:3], ["/", episode, lesson])
        self.assertEqual(candidates.count("/"), 1)
        self.assertEqual(candidates.count(lesson), 1)
        self.assertNotIn("/accounts/login/", candidates)

    def test_homepage_hit_needs_no_recent_path_write(self) -> None:
        backend_type = type(page_cache._backend())
        with (
            patch("core.cache_backends.FailOpenRedisCache", backend_type),
            patch.object(backend_type, "record_recent_path", create=True) as record,
        ):
            self.assertEqual(self.client.get("/", SERVER_SOFTWARE="gunicorn/25").status_code, 200)
            hit = self.client.get("/", SERVER_SOFTWARE="gunicorn/25")

        self.assertEqual(hit.headers.get("X-Page-Cache"), "HIT")
        record.assert_not_called()

    def test_real_podcast_miss_and_cued_hit_record_only_the_public_path(self) -> None:
        path = self._episode_path()
        backend_type = type(page_cache._backend())
        with (
            patch("core.cache_backends.FailOpenRedisCache", backend_type),
            patch.object(backend_type, "record_recent_path", create=True) as record,
        ):
            miss = self.client.get(path, SERVER_SOFTWARE="gunicorn/25")
            hit = self.client.get(f"{path}?t=90&utm_source=test", SERVER_SOFTWARE="gunicorn/25")
            edge_hit = self.client.get(
                path, SERVER_SOFTWARE="gunicorn/25", HTTP_USER_AGENT="dtc-edge-warm/1.0"
            )
            internal_hit = self.client.get(path)

        self.assertEqual(miss.status_code, 200)
        for response in (hit, edge_hit, internal_hit):
            self.assertEqual(response.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual([call.args[1] for call in record.call_args_list], [path, path])

    def test_a_release_with_the_same_render_inputs_finds_every_page_stored(self) -> None:
        with patch("core.render_fingerprint.render_fingerprint", return_value="f1"):
            with override_settings(SOURCE_SHA="a" * 40):
                first = page_cache_warm.warm_release()
            with override_settings(SOURCE_SHA="b" * 40):
                second = page_cache_warm.warm_release()
        self.assertGreater(first.stored, 0)
        self.assertEqual(second.stored, 0)
        self.assertEqual(second.already_cached, first.stored + first.already_cached)

    def test_a_newer_release_stops_an_older_warm_within_one_batch(self) -> None:
        paths = [self.lesson_url()] * 50
        requested: list[str] = []
        original_get = page_cache_warm._outcome

        def outcome(response: Any) -> str:
            requested.append(response.wsgi_request.path)
            if len(requested) == 3:
                # A newer release boots mid-run and claims its own warm.
                with override_settings(SOURCE_SHA="b" * 40):
                    self.assertTrue(page_cache_warm.claim_release(page_cache._release_identity()))
            return original_get(response)

        with (
            override_settings(SOURCE_SHA="a" * 40),
            patch.object(page_cache_warm, "warm_candidates", return_value=paths),
            patch.object(page_cache_warm, "_outcome", side_effect=outcome),
        ):
            result = page_cache_warm.warm_release(batch_size=5)

        self.assertTrue(result.superseded)
        self.assertTrue(result.stopped_early)
        self.assertEqual(len(requested), 5)
        # The older run leaves the newer release's mark in place.
        self.assertEqual(page_cache._backend().get(page_cache_warm.RUNNING_KEY), "b" * 40)
        self.assertTrue(page_cache_warm.still_running("b" * 40))
        self.assertFalse(page_cache_warm.still_running("a" * 40))

    def test_the_default_budget_keeps_a_run_under_two_minutes(self) -> None:
        self.assertLessEqual(page_cache_warm.DEFAULT_MAX_SECONDS, 110)
        result = page_cache_warm.warm_release(max_seconds=0.0)
        self.assertTrue(result.stopped_early)
        self.assertEqual(result.stored, 0)

    def test_a_finished_warm_releases_its_mark_and_logs_cpu_seconds(self) -> None:
        with self.assertLogs("core.page_cache_warm", level="INFO") as logs:
            result = page_cache_warm.warm_release(max_pages=2)
        self.assertFalse(result.superseded)
        self.assertIsNone(page_cache._backend().get(page_cache_warm.RUNNING_KEY))
        self.assertTrue(any("cpu_seconds=" in line for line in logs.output), logs.output)
        self.assertGreaterEqual(result.cpu_seconds, 0.0)

    def test_refused_store_does_not_count_an_old_entry_as_warmed(self) -> None:
        path = self._episode_path()
        self.client.get(path)
        page_cache.invalidate_anonymous_page_cache()

        with patch.object(page_cache, "_storable_response", return_value=False):
            response = self.client.get(path)

        key = page_cache.lookup_key(response.wsgi_request)
        self.assertIsNotNone(page_cache._backend().get(key))
        self.assertEqual(page_cache_warm._outcome(response), "skipped")

    def test_signed_in_reader_is_never_served_the_warmed_entry(self) -> None:
        page_cache_warm.warm_release()
        user = get_user_model().objects.create_user(
            username="reader", email="reader@example.com", password="pw"
        )
        self.client.force_login(user)

        response = self.client.get(self.lesson_url())

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("X-Page-Cache", response.headers)
        self.assertIn("private", response.headers.get("Cache-Control", ""))

    def test_warm_request_carries_no_cookie_or_credential(self) -> None:
        seen: list[Any] = []
        original = page_cache.lookup_key

        def spy(request: Any) -> str | None:
            seen.append((dict(request.COOKIES), request.META.get("HTTP_AUTHORIZATION")))
            return original(request)

        with patch("core.page_cache.lookup_key", side_effect=spy):
            page_cache_warm.warm_release(max_pages=3)

        self.assertTrue(seen)
        for cookies, authorization in seen:
            self.assertEqual(cookies, {})
            self.assertIsNone(authorization)


class PreviousReleasePathsTests(SharedWorldTestCase):
    def test_database_cache_backend_lists_nothing(self) -> None:
        self.assertEqual(page_cache_warm.previous_release_paths("current"), [])

    def test_redis_keys_yield_only_other_scope_query_free_cacheable_pages(self) -> None:
        marker = f"anon-page:v{page_cache.PAGE_CACHE_KEY_VERSION}:"
        prefix = f"dtc:production:anonymous_pages:1:{marker}"
        lesson_view = "courses.views.shared_course.shared_lesson_view"
        keys = [
            f"{prefix}old:{lesson_view}:/courses/a/b/c:{_EMPTY}",
            f"{prefix}old:{lesson_view}:/courses/a/b/c:{_EMPTY}",  # duplicate
            f"{prefix}old:content.public_views.podcast_detail:/podcast/s01/e01-x:{_EMPTY}",
            f"{prefix}current:{lesson_view}:/courses/a/b/d:{_EMPTY}",  # this scope
            f"{prefix}old:{lesson_view}:/courses/a/b/d:{_EMPTY}",  # stored here already
            f"{prefix}old:{lesson_view}:/courses/a/b/e:{'f' * 64}",  # had a query
            f"{prefix}old:content.public_views.event_registration_verify:/events/registration/verify:{_EMPTY}",
            f"{prefix}old:{lesson_view}:/wiki/a:b:{_EMPTY}",  # a colon inside the path
        ]
        client = SimpleNamespace(scan_iter=lambda **_kwargs: [key.encode() for key in keys])
        backend = SimpleNamespace(
            _cache=SimpleNamespace(get_client=lambda **_kwargs: client),
            make_key=lambda key: f"dtc:production:anonymous_pages:1:{key}",
        )

        with patch("core.page_cache._backend", return_value=backend):
            paths = page_cache_warm.previous_release_paths("current")

        self.assertEqual(paths, ["/courses/a/b/c", "/podcast/s01/e01-x", "/wiki/a:b"])
