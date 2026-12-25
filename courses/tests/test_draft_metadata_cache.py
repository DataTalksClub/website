"""Autosave metadata must revalidate after the short local TTL."""

from time import time
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from core.cache_backends import DeferredCacheValue
from core.ttl_cache import TieredTTLCache
from courses.services.module_homework import peek_tiered_cache, store_tiered_cache_value


class DraftMetadataCacheTests(SimpleTestCase):
    def setUp(self):
        self.cache: TieredTTLCache[tuple[int, tuple[()]], dict[str, int]] = TieredTTLCache(
            "tests.draft_meta", ttl_seconds=5, shared_ttl_seconds=300
        )
        self.key = (42, ())
        self.gen_key = self.cache._shared._generation_key()
        self.entry_key = self.cache._shared._entry_key(self.key)
        self.backend = Mock(supports_deferred_get_many=True)
        backend = patch.object(self.cache._shared, "_backend", return_value=self.backend)
        backend.start()
        self.addCleanup(backend.stop)
        self.original = {"version": 1}
        with patch("courses.services.module_homework.enqueue_shared_cache_write"):
            store_tiered_cache_value(
                self.cache, self.key, self.original, generation="one", entry_key=self.entry_key
            )
        # Simulate the pause between answers without expiring the shared row.
        self.cache._entries.clear()

    def test_same_generation_avoids_deserializing_the_fallback(self):
        serializer = Mock()
        self.backend.get_many.return_value = {
            self.gen_key: "one",
            self.entry_key: DeferredCacheValue(b"payload", serializer),
        }
        hit, value, *_ = peek_tiered_cache(self.cache, self.key)
        self.assertTrue(hit)
        self.assertIs(value, self.original)
        serializer.loads.assert_not_called()
        self.backend.get_many.assert_called_once_with(
            [self.gen_key, self.entry_key], deferred_keys={self.entry_key}
        )
        self.assertTrue(self.cache.holds(self.key))

    def test_replaced_generation_loads_fresh_metadata_from_the_same_read(self):
        serializer = Mock()
        serializer.loads.return_value = ("two", repr(self.key), (time(), {"version": 2}))
        self.backend.get_many.return_value = {
            self.gen_key: "two",
            self.entry_key: DeferredCacheValue(b"payload", serializer),
        }
        hit, value, *_ = peek_tiered_cache(self.cache, self.key)
        self.assertTrue(hit)
        self.assertEqual(value, {"version": 2})
        serializer.loads.assert_called_once_with(b"payload")
        self.backend.get_many.assert_called_once()

    def test_strict_read_rejects_an_unexpired_copy_after_another_worker_invalidates(self):
        with patch("courses.services.module_homework.enqueue_shared_cache_write"):
            store_tiered_cache_value(
                self.cache, self.key, self.original, generation="one", entry_key=self.entry_key
            )
        self.backend.get_many.return_value = {
            self.gen_key: "two",
            self.entry_key: ("one", repr(self.key), (time(), self.original)),
        }
        self.assertTrue(self.cache.holds(self.key))
        self.assertFalse(
            peek_tiered_cache(self.cache, self.key, require_current_generation=True)[0]
        )

    def test_missing_entry_or_missing_generation_cannot_revalidate_old_copy(self):
        serializer = Mock()
        serializer.loads.return_value = ("one", repr(self.key), (time(), self.original))
        for found in (
            {},
            {self.gen_key: "one"},
            {self.entry_key: DeferredCacheValue(b"payload", serializer)},
            {self.gen_key: "two", self.entry_key: DeferredCacheValue(b"payload", serializer)},
        ):
            self.backend.get_many.return_value = found
            self.assertFalse(peek_tiered_cache(self.cache, self.key)[0])
            self.assertFalse(self.cache.holds(self.key))

    def test_retained_copy_expires_even_if_generation_has_not_changed(self):
        # A backend may retain the payload longer than its original TTL.
        self.backend.get_many.return_value = {
            self.gen_key: "one",
            self.entry_key: ("one", repr(self.key), (time(), self.original)),
        }
        later = time() + 301
        with (
            patch("core.ttl_cache._wall_clock", return_value=later),
            patch("courses.services.module_homework._wall_clock", return_value=later),
        ):
            self.assertFalse(peek_tiered_cache(self.cache, self.key)[0])
        self.backend.get_many.assert_called_once_with([self.gen_key, self.entry_key])
