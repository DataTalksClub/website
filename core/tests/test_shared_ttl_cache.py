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


class TieredTTLCacheTests(TestCase):
    """``TieredTTLCache``: one computation per TTL for every worker (intake 81894e85)."""

    def setUp(self) -> None:
        from core.ttl_cache import TieredTTLCache

        caches["default"].clear()
        self.cache: TieredTTLCache[str, list[str]] = TieredTTLCache(
            "tests.tiered_ttl",
            ttl_seconds=5.0,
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

    def test_value_is_never_served_past_its_compute_time_plus_ttl(self) -> None:
        from unittest import mock

        clock = {"wall": 1000.0, "mono": 50.0}
        with (
            mock.patch("core.ttl_cache._wall_clock", lambda: clock["wall"]),
            mock.patch("core.ttl_cache._monotonic", lambda: clock["mono"]),
        ):
            self.cache.get_or_compute("key", self._compute)
            # Another worker picks the shared entry up four seconds later ...
            clock["wall"] += 4.0
            clock["mono"] += 4.0
            self.cache.clear()
            self.cache.get_or_compute("key", self._compute)
            self.assertEqual(self.calls, 1)
            # ... and keeps it only for the one second left, not five more.
            clock["wall"] += 1.5
            clock["mono"] += 1.5
            caches["default"].clear()
            self.assertEqual(self.cache.get_or_compute("key", self._compute), ["value", "2"])

    def test_matching_write_invalidates_the_local_and_shared_copies(self) -> None:
        self.cache.get_or_compute("key", self._compute)
        family = Course.objects.create(slug="tiered-family", title="Tiered family", visible=True)
        self.assertEqual(self.cache.get_or_compute("key", self._compute), ["value", "1"])
        TestimonialModel.objects.create(
            course=family, placement="course", name="Learner", quote="Great"
        )
        self.assertEqual(self.cache.get_or_compute("key", self._compute), ["value", "2"])
        clear_all_ttl_caches()
        self.assertEqual(self.cache.get_or_compute("key", self._compute), ["value", "3"])
