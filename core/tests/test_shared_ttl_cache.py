"""``SharedTTLCache``: one entry for every worker, invalidated by model writes."""

from __future__ import annotations

from django.core.cache import caches
from django.test import TestCase, override_settings

from core.ttl_cache import SharedTTLCache, clear_all_ttl_caches, invalidate_ttl_caches_for_model
from courses.models import Course
from courses.models import Testimonial as TestimonialModel


class SharedTTLCacheTests(TestCase):
    def setUp(self) -> None:
        caches["default"].clear()
        self.cache: SharedTTLCache[str, list[str]] = SharedTTLCache(
            "tests.shared_ttl",
            ttl_seconds=60.0,
            invalidated_by_labels=frozenset({"courses.testimonial"}),
        )
        self.calls = 0

    def _compute(self) -> list[str]:
        self.calls += 1
        return ["value", str(self.calls)]

    def test_second_read_is_served_from_the_shared_backend(self) -> None:
        first = self.cache.get_or_compute("key", self._compute)
        second = self.cache.get_or_compute("key", self._compute)
        self.assertEqual(first, second)
        self.assertEqual(self.calls, 1)
        # Every read unpickles a fresh copy, so callers may decorate it.
        second.append("decorated")
        self.assertEqual(self.cache.get_or_compute("key", self._compute), ["value", "1"])

    def test_keys_do_not_collide(self) -> None:
        self.cache.get_or_compute("a", self._compute)
        self.cache.get_or_compute("b", self._compute)
        self.assertEqual(self.calls, 2)

    def test_matching_model_write_invalidates_every_reader(self) -> None:
        self.cache.get_or_compute("key", self._compute)
        family = Course.objects.create(slug="ttl-family", title="TTL family", visible=True)
        # Unrelated model: entry survives.
        self.assertEqual(self.cache.get_or_compute("key", self._compute), ["value", "1"])
        TestimonialModel.objects.create(
            course=family, placement="course", name="Learner", quote="Great"
        )
        self.assertEqual(self.cache.get_or_compute("key", self._compute), ["value", "2"])

    def test_invalidation_helper_and_clear_all(self) -> None:
        self.cache.get_or_compute("key", self._compute)
        self.assertTrue(invalidate_ttl_caches_for_model(TestimonialModel))
        self.cache.get_or_compute("key", self._compute)
        clear_all_ttl_caches()
        self.cache.get_or_compute("key", self._compute)
        self.assertEqual(self.calls, 3)

    def test_entries_are_scoped_to_the_deployed_build(self) -> None:
        with override_settings(SOURCE_SHA="a" * 40):
            self.cache.get_or_compute("key", self._compute)
            self.cache.get_or_compute("key", self._compute)
        with override_settings(SOURCE_SHA="b" * 40):
            self.cache.get_or_compute("key", self._compute)
        self.assertEqual(self.calls, 2)


class PrefetchedGetManyTests(TestCase):
    """``get_many_or_compute`` serves one prefetched batch with no extra round trip."""

    def setUp(self) -> None:
        caches["default"].clear()
        self.cache: SharedTTLCache[str, list[str]] = SharedTTLCache(
            "tests.shared_get_many_prefetch",
            ttl_seconds=60.0,
        )
        self.calls = 0

    def _compute(self, tag: str) -> list[str]:
        self.calls += 1
        return ["value", tag, str(self.calls)]

    def test_prefetched_batch_costs_zero_extra_get_many(self) -> None:
        from unittest import mock

        from core.request_cache import bind_request_memo, reset_request_memo
        from core.ttl_cache import prefetch_shared_entries

        token = bind_request_memo()
        try:
            seeded = self.cache.get_many_or_compute(
                {"a": lambda: self._compute("a"), "b": lambda: self._compute("b")}
            )
            self.assertEqual(self.calls, 2)
            prefetch_shared_entries([(self.cache, "a"), (self.cache, "b")])
            backend = self.cache._backend()
            with mock.patch.object(backend, "get_many", wraps=backend.get_many) as spy:
                served = self.cache.get_many_or_compute(
                    {
                        "a": lambda: self.fail("prefetched 'a' must not recompute"),
                        "b": lambda: self.fail("prefetched 'b' must not recompute"),
                    }
                )
            self.assertEqual(served, seeded)
            self.assertEqual(spy.call_count, 0)
            self.assertEqual(self.calls, 2)
        finally:
            reset_request_memo(token)

    def test_mixed_generation_prefetch_falls_back_without_stale(self) -> None:
        from core.request_cache import bind_request_memo, reset_request_memo
        from core.ttl_cache import prefetch_shared_entries

        token = bind_request_memo()
        try:
            seeded = self.cache.get_many_or_compute(
                {"a": lambda: self._compute("a"), "b": lambda: self._compute("b")}
            )
            prefetch_shared_entries([(self.cache, "a")])
            self.cache.clear()  # rotate the generation; prefetched 'a' is now stale
            reseeded_b = self.cache.get_many_or_compute({"b": lambda: self._compute("b")})
            prefetch_shared_entries([(self.cache, "b")])
            served = self.cache.get_many_or_compute(
                {"a": lambda: self._compute("a"), "b": lambda: self._compute("b")}
            )
            self.assertEqual(self.calls, 4)
            self.assertNotEqual(served["a"], seeded["a"])
            self.assertEqual(served["b"], reseeded_b["b"])
        finally:
            reset_request_memo(token)


class TieredTTLCacheTests(TestCase):
    """``TieredTTLCache``: one computation per TTL for every worker (intake 81894e85)."""

    def setUp(self) -> None:
        from core.ttl_cache import TieredTTLCache

        caches["default"].clear()
        self.cache: TieredTTLCache[str, list[str]] = TieredTTLCache(
            "tests.tiered_ttl",
            ttl_seconds=5.0,
            shared_ttl_seconds=60.0,
            invalidated_by_labels=frozenset({"courses.testimonial"}),
        )
        self.calls = 0

    def _compute(self) -> list[str]:
        self.calls += 1
        return ["value", str(self.calls)]

    def test_another_worker_reads_the_shared_entry_instead_of_computing(self) -> None:
        self.assertEqual(self.cache.get_or_compute("key", self._compute), ["value", "1"])
        # A second worker has no local copy: dropping ours models it.
        self.cache.clear()
        self.assertEqual(self.cache.get_or_compute("key", self._compute), ["value", "1"])
        self.assertEqual(self.calls, 1)

    def test_local_copy_lives_five_seconds_then_rereads_the_shared_entry(self) -> None:
        from unittest import mock

        clock = {"wall": 1000.0, "mono": 50.0}
        with (
            mock.patch("core.ttl_cache._wall_clock", lambda: clock["wall"]),
            mock.patch("core.ttl_cache._monotonic", lambda: clock["mono"]),
            mock.patch.object(
                self.cache._shared, "get_or_compute", wraps=self.cache._shared.get_or_compute
            ) as shared_reads,
        ):
            self.cache.get_or_compute("key", self._compute)
            clock["wall"] += 4.9
            clock["mono"] += 4.9
            self.cache.get_or_compute("key", self._compute)
            self.assertEqual(shared_reads.call_count, 1)
            clock["wall"] += 0.2
            clock["mono"] += 0.2
            self.assertEqual(self.cache.get_or_compute("key", self._compute), ["value", "1"])
            self.assertEqual(shared_reads.call_count, 2)
            self.assertEqual(self.calls, 1)

    def test_local_copy_never_outlives_the_shared_entry(self) -> None:
        from unittest import mock

        clock = {"wall": 1000.0, "mono": 50.0}
        with (
            mock.patch("core.ttl_cache._wall_clock", lambda: clock["wall"]),
            mock.patch("core.ttl_cache._monotonic", lambda: clock["mono"]),
        ):
            self.cache.get_or_compute("key", self._compute)
            # Another worker picks the shared entry up 58 s after it was computed
            # and keeps it only for the 2 s the shared entry has left.
            clock["wall"] += 58.0
            clock["mono"] += 58.0
            self.cache.clear()
            self.cache.get_or_compute("key", self._compute)
            clock["wall"] += 2.5
            clock["mono"] += 2.5
            caches["default"].clear()  # the backend expired the shared entry
            self.assertEqual(self.cache.get_or_compute("key", self._compute), ["value", "2"])

    def test_matching_write_invalidates_the_local_and_shared_copies(self) -> None:
        self.cache.get_or_compute("key", self._compute)
        family = Course.objects.create(slug="tiered-family", title="Tiered family", visible=True)
        self.assertEqual(self.cache.get_or_compute("key", self._compute), ["value", "1"])
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            TestimonialModel.objects.create(
                course=family, placement="course", name="Learner", quote="Great"
            )
            # Invalidated at once, in this worker and for every other one.
            self.assertEqual(self.cache.get_or_compute("key", self._compute), ["value", "2"])
            self.cache.clear()
            self.assertEqual(self.cache.get_or_compute("key", self._compute), ["value", "2"])
        # A value computed before the writer committed is dropped again on commit.
        self.assertTrue(callbacks)
        for callback in callbacks:
            callback()
        self.cache.clear()
        self.assertEqual(self.cache.get_or_compute("key", self._compute), ["value", "3"])
        clear_all_ttl_caches()
        self.assertEqual(self.cache.get_or_compute("key", self._compute), ["value", "4"])
