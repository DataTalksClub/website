"""Batched site-wide cache round trips (speed-neon page-cache-batch).

Live ``078dfea`` prod metrics showed even cached/low-DB anonymous pages paying
4.5-12.5 sequential Redis round trips (~10-20 ms each on the production link):
the generation seed was one ``ADD`` per missing token, a store was one write
for the page and one more for the request's shared values, ``prefetch=False``
gallery values were one ``GET`` (and one ``SET``) each, and several
``SharedTTLCache`` keys were one ``get_many`` each.  These tests pin the
batched shapes: one ``EVAL``/``get_many`` per group, unchanged semantics
(invalidation, stale-while-revalidate, stampede seeding, fail-open) and an
unchanged gallery manifest.
"""

from __future__ import annotations

from typing import Any
from unittest import mock

from django.http import HttpResponse
from django.test import TestCase, override_settings

from content.tests.test_public_page_query_budgets import _drop_process_caches
from core import page_cache
from core.page_cache import reset_page_cache_state
from core.request_cache import bind_request_memo, reset_request_memo
from core.shared_public_cache import shared_public_value
from courses.tests.test_shared_course_routes import SharedWorldTestCase


class _CountingBackend:
    """Every call a request makes on one cache backend, by method name."""

    def __init__(self, real: Any) -> None:
        self.real = real
        self.calls: list[str] = []
        self.get_many_keys: list[list[str]] = []

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self.real, name)
        if name not in {
            "get",
            "get_many",
            "set",
            "add",
            "delete",
            "set_many",
            "delete_many",
            "set_many_pickled",
            "add_many_nx",
        }:
            return attribute

        def counted(*args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            if name == "get_many":
                keys = args[0] if args else kwargs.get("keys", [])
                self.get_many_keys.append(list(keys))
            return attribute(*args, **kwargs)

        return counted


class _OneTripBackend(_CountingBackend):
    """The production backend's shape: all writes in one ``set_many_pickled``."""

    def set_many_pickled(self, items: dict[str, tuple[bytes, int]]) -> None:
        import pickle

        self.calls.append("set_many_pickled")
        for key, (blob, ttl) in items.items():
            self.real.set(key, pickle.loads(blob), ttl)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class GenerationSeedBatchTests(TestCase):
    """A cold cache seeds every generation token in one round trip."""

    def setUp(self) -> None:
        super().setUp()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def test_missing_tokens_go_out_in_one_add_many_nx(self) -> None:
        from core.page_cache import _all_generation_keys, _seed_tokens

        real = page_cache._backend()
        counting = _CountingBackend(real)
        won: dict[str, bool] = {}

        def add_many_nx(items: dict[str, tuple[Any, int]]) -> dict[str, bool]:
            counting.calls.append("add_many_nx")
            return {key: won.setdefault(key, True) for key in items}

        counting.add_many_nx = add_many_nx  # type: ignore[attr-defined]
        with mock.patch.object(page_cache, "_backend", lambda: counting):
            tokens = _seed_tokens({}, _all_generation_keys())
        self.assertIsNotNone(tokens)
        assert tokens is not None
        self.assertEqual(set(tokens), set(_all_generation_keys()))
        # One batch write, no per-key add and no re-read of the winners.
        self.assertEqual(counting.calls.count("add_many_nx"), 1)
        self.assertNotIn("add", counting.calls)
        self.assertNotIn("get", counting.calls)
        self.assertNotIn("get_many", counting.calls)

    def test_a_lost_seed_race_is_re_read_in_one_get_many(self) -> None:
        from core.page_cache import _GENERATION_KEY, _GENERATION_TTL_SECONDS, _seed_tokens

        real = page_cache._backend()
        real.set(_GENERATION_KEY, "winner-token", _GENERATION_TTL_SECONDS)
        counting = _CountingBackend(real)

        def add_many_nx(items: dict[str, tuple[Any, int]]) -> dict[str, bool]:
            counting.calls.append("add_many_nx")
            return dict.fromkeys(items, False)

        counting.add_many_nx = add_many_nx  # type: ignore[attr-defined]
        with mock.patch.object(page_cache, "_backend", lambda: counting):
            tokens = _seed_tokens({}, [_GENERATION_KEY])
        # Another worker won while this request seeded: the stored token.
        self.assertEqual(tokens, {_GENERATION_KEY: "winner-token"})
        self.assertEqual(counting.calls.count("add_many_nx"), 1)
        self.assertEqual(counting.calls.count("get_many"), 1)

    def test_backends_without_the_batch_keep_the_per_key_loop(self) -> None:
        from core.page_cache import _GENERATION_KEY, _seed_tokens

        class NoBatchBackend(_CountingBackend):
            @property
            def add_many_nx(self):  # type: ignore[no-redef]
                raise AttributeError("no batch writer")

        real = page_cache._backend()
        counting = NoBatchBackend(real)
        with mock.patch.object(page_cache, "_backend", lambda: counting):
            tokens = _seed_tokens({}, [_GENERATION_KEY])
        self.assertIsNotNone(tokens)
        self.assertIn("add", counting.calls)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class PrefetchManyTests(TestCase):
    """``prefetch_shared_public_many`` serves later reads without extra GETs."""

    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _builder(self) -> str:
        return "batched"

    def test_one_get_many_serves_several_prefetch_false_reads(self) -> None:
        from core.shared_public_cache import _manifest_key, prefetch_shared_public_many

        real = page_cache._backend()
        counting = _CountingBackend(real)

        def build() -> str:
            return "batched"

        def render_once() -> tuple[str, str]:
            token = bind_request_memo("/courses/batch-probe")
            try:
                with (
                    mock.patch.object(page_cache, "_backend", lambda: counting),
                    mock.patch("core.shared_public_cache._backend", lambda: counting),
                ):
                    return (
                        shared_public_value("batch-probe", build, parts=(1,), prefetch=False),
                        shared_public_value("batch-probe", build, parts=(2,), prefetch=False),
                    )
            finally:
                reset_request_memo(token)

        # First render builds both values (individual misses, buffered writes).
        self.assertEqual(render_once(), ("batched", "batched"))
        counting.calls.clear()
        token = bind_request_memo("/courses/batch-probe")
        try:
            with (
                mock.patch.object(page_cache, "_backend", lambda: counting),
                mock.patch("core.shared_public_cache._backend", lambda: counting),
            ):
                prefetch_shared_public_many(
                    [
                        ("batch-probe", (1,), "", build, None, None),
                        ("batch-probe", (2,), "", build, None, None),
                    ]
                )
                first = shared_public_value("batch-probe", build, parts=(1,), prefetch=False)
                second = shared_public_value("batch-probe", build, parts=(2,), prefetch=False)
                self.assertEqual((first, second), ("batched", "batched"))
                # The manifest read (absent) plus the one batch prefetch; the
                # reads themselves cost no round trip.
                self.assertLessEqual(counting.calls.count("get_many"), 2, counting.calls)
                self.assertNotIn("get", counting.calls)
                # ``prefetch=False`` values never join the page's manifest.
                manifest = real.get(_manifest_key("/courses/batch-probe"))
                self.assertTrue(manifest is None or manifest.get("keys") == [])
        finally:
            reset_request_memo(token)

    def test_prefetch_false_builds_still_store_at_once(self) -> None:
        # The gallery tests observe ``prefetch=False`` builds through the
        # backend's ``set``; batching must not reroute them.
        real = page_cache._backend()
        counting = _CountingBackend(real)
        token = bind_request_memo("/courses/batch-immediate")
        try:
            with (
                mock.patch.object(page_cache, "_backend", lambda: counting),
                mock.patch("core.shared_public_cache._backend", lambda: counting),
            ):
                value = shared_public_value(
                    "batch-immediate", self._builder, parts=(1,), prefetch=False
                )
                self.assertEqual(value, "batched")
                self.assertIn("set", counting.calls)
        finally:
            reset_request_memo(token)
        # ... and the next request reads the stored value back.
        token = bind_request_memo("/courses/batch-immediate")
        try:
            with (
                mock.patch.object(page_cache, "_backend", lambda: counting),
                mock.patch("core.shared_public_cache._backend", lambda: counting),
            ):
                again = shared_public_value(
                    "batch-immediate", self._builder, parts=(1,), prefetch=False
                )
                self.assertEqual(again, "batched")
        finally:
            reset_request_memo(token)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class StoreStealsFlushTests(TestCase):
    """The page entry and the request's built values go out in one EVAL."""

    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def test_page_and_values_share_one_set_many_pickled(self) -> None:
        real = page_cache._backend()
        counting = _OneTripBackend(real)
        token = bind_request_memo("/courses/store-steals")
        try:
            with (
                mock.patch.object(page_cache, "_backend", lambda: counting),
                mock.patch("core.shared_public_cache._backend", lambda: counting),
            ):
                self.assertEqual(shared_public_value("store-steals", lambda: "v", parts=(1,)), "v")
                page_cache.store_response(
                    "page-key",
                    HttpResponse("<html></html>", content_type="text/html"),
                )
                self.assertEqual(counting.calls.count("set_many_pickled"), 1)
                self.assertNotIn("set", counting.calls)
        finally:
            reset_request_memo(token)
        self.assertEqual(real.get("page-key")["status"], 200)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class SharedTTLBatchTests(TestCase):
    """``get_many_or_compute`` reads and writes several keys in one round trip."""

    def setUp(self) -> None:
        super().setUp()
        from django.core.cache import caches

        caches["default"].clear()

    def test_several_keys_cost_one_get_many_and_one_batched_write(self) -> None:
        from django.core.cache import caches

        from core.ttl_cache import SharedTTLCache

        counting = _CountingBackend(caches["default"])
        cache: SharedTTLCache[str, str] = SharedTTLCache("tests.batch_ttl", ttl_seconds=60.0)
        calls: list[str] = []

        def compute_a() -> str:
            calls.append("a")
            return "A"

        def compute_b() -> str:
            calls.append("b")
            return "B"

        with mock.patch.object(SharedTTLCache, "_backend", staticmethod(lambda: counting)):
            first = cache.get_many_or_compute({"a": compute_a, "b": compute_b})
            self.assertEqual(first, {"a": "A", "b": "B"})
            self.assertEqual(counting.calls.count("get_many"), 1)
            second = cache.get_many_or_compute({"a": lambda: "A2", "b": lambda: "B2"})
            self.assertEqual(second, {"a": "A", "b": "B"})
            self.assertEqual(counting.calls.count("get_many"), 2)
            self.assertEqual(calls, ["a", "b"])


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class GallerySelectionBatchTests(SharedWorldTestCase):
    """A warm gallery miss reads no shared value one by one."""

    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def test_warm_gallery_miss_batches_every_shared_read(self) -> None:
        from django.core.cache import caches

        from core.access_log_context import PAGE_CACHE_ENVIRON_KEY

        path = "/courses/projects"
        anon = _CountingBackend(caches["anonymous_pages"])
        default = _CountingBackend(caches["default"])
        with (
            mock.patch.object(page_cache, "_backend", lambda: anon),
            mock.patch("core.shared_public_cache._backend", lambda: anon),
            mock.patch(
                "core.ttl_cache.SharedTTLCache._backend",
                staticmethod(lambda: default),
            ),
        ):
            first = self.client.get(path)
            self.assertEqual(first.status_code, 200, path)
            second = self.client.get(path)
            self.assertEqual(second.status_code, 200, path)
            from core.page_cache import drop_stored_pages

            drop_stored_pages(
                "courses.views.site_project_gallery.site_project_gallery_view", [path]
            )
            anon.calls.clear()
            anon.get_many_keys.clear()
            default.calls.clear()
            miss = self.client.get(path)
            self.assertEqual(miss.status_code, 200, path)
            self.assertEqual(miss.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "miss")
        # Every shared value came from a get_many (the lookup, the manifest
        # prefetch, the selection batch); none was read one by one.
        self.assertNotIn("get", anon.calls, anon.calls)
        self.assertLessEqual(anon.calls.count("get_many"), 4, anon.get_many_keys)
