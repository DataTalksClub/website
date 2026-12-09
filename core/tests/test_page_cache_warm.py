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
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings

from content import catalogue
from content.tests.test_public_page_query_budgets import _drop_process_caches
from core import page_cache, page_cache_warm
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
        for path in (self.lesson_url(), self._episode_path()):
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
        candidates = page_cache_warm.warm_candidates(page_cache._release_identity())

        self.assertIn(self.lesson_url(), candidates)
        self.assertIn(self._episode_path(), candidates)
        for path in candidates:
            with self.subTest(path=path):
                self.assertTrue(path.startswith("/"))
                self.assertNotIn("?", path)
                self.assertFalse(path.startswith("/events/registration"))
                self.assertFalse(path.startswith("/accounts"))

    def test_candidates_cover_every_cacheable_sitemap_family(self) -> None:
        # Intake a76a3764: books, people, wiki ... -- the whole crawler surface.
        sitemap = page_cache_warm.sitemap_paths()
        candidates = set(page_cache_warm.warm_candidates(page_cache._release_identity()))
        self.assertTrue(sitemap)
        self.assertLessEqual(set(sitemap), candidates)
        for family in ("/books/", "/people/", "/blog/", "/podcast/"):
            with self.subTest(family=family):
                self.assertTrue(any(path.startswith(family) for path in sitemap))
        for path in sitemap:
            self.assertTrue(page_cache_warm._cacheable_path(path), path)

    def test_a_new_release_re_renders_content_only_pages_it_kept(self) -> None:
        # The stored copy survives the deploy (same render fingerprint) and is
        # served meanwhile, but the warm replaces it with the new code's render.
        person = next(path for path in page_cache_warm.sitemap_paths() if "/people/" in path)
        with patch("core.render_fingerprint.render_fingerprint", return_value="f1"):
            with override_settings(SOURCE_SHA="a" * 40):
                self.client.get(person)
                self.assertEqual(self.client.get(person).headers.get("X-Page-Cache"), "HIT")
            with override_settings(SOURCE_SHA="b" * 40):
                self.assertEqual(self.client.get(person).headers.get("X-Page-Cache"), "HIT")
                key = page_cache.lookup_key(self.client.get(person).wsgi_request)
                assert key is not None
                self.assertEqual(page_cache.stored_release(key), "a" * 40)
                result = page_cache_warm.warm_release()
                self.assertGreater(result.refreshed, 0)
                self.assertEqual(page_cache.stored_release(key), "b" * 40)
                again = page_cache_warm.warm_release(claim=False)
                self.assertEqual(again.refreshed, 0)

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

    def test_redis_keys_yield_only_older_query_free_cacheable_pages(self) -> None:
        marker = f"anon-page:v{page_cache.PAGE_CACHE_KEY_VERSION}:"
        prefix = f"dtc:production:anonymous_pages:1:{marker}"
        lesson_view = "courses.views.shared_course.shared_lesson_view"
        keys = [
            f"{prefix}old:{lesson_view}:/courses/a/b/c:{_EMPTY}",
            f"{prefix}old:{lesson_view}:/courses/a/b/c:{_EMPTY}",  # duplicate
            f"{prefix}old:content.public_views.podcast_detail:/podcast/s01/e01-x:{_EMPTY}",
            f"{prefix}current:{lesson_view}:/courses/a/b/d:{_EMPTY}",  # this release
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
