"""Thread-safe per-process monotonic TTL cache with model-write invalidation."""

from __future__ import annotations

import threading
from collections.abc import Callable, Hashable
from time import monotonic as _monotonic
from typing import Any

from django.db.models import Model

DEFAULT_TTL_SECONDS = 5.0

_registry_lock = threading.Lock()
_registered_caches: list[MonotonicTTLCache[Any, Any]] = []


class MonotonicTTLCache[K: Hashable, V]:
    """Per-process TTL cache keyed by ``K`` using ``time.monotonic``.

    Values are computed outside the lock so slow database reads do not
    serialize concurrent readers.  Exceptions from ``compute`` are never
    cached.
    """

    def __init__(
        self,
        *,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        invalidated_by_labels: frozenset[str] = frozenset(),
        invalidated_by_apps: frozenset[str] = frozenset(),
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self.invalidated_by_labels = invalidated_by_labels
        self.invalidated_by_apps = invalidated_by_apps
        self._lock = threading.Lock()
        self._entries: dict[K, tuple[float, V]] = {}
        with _registry_lock:
            _registered_caches.append(self)

    def get_or_compute(self, key: K, compute: Callable[[], V]) -> V:
        now = _monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                expires_at, value = entry
                if now < expires_at:
                    return value

        value = compute()
        expires_at = _monotonic() + self.ttl_seconds
        with self._lock:
            self._entries[key] = (expires_at, value)
        return value

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def matches_model(self, sender: type[Model]) -> bool:
        meta = getattr(sender, "_meta", None)
        if meta is None:
            return False
        return (
            meta.label_lower in self.invalidated_by_labels
            or meta.app_label in self.invalidated_by_apps
        )


def invalidate_ttl_caches_for_model(sender: type[Model]) -> bool:
    """Clear every registered TTL cache that depends on ``sender``.

    Returns ``True`` when at least one cache matched ``sender``.
    """

    with _registry_lock:
        caches = tuple(_registered_caches)
    matched = False
    for cache in caches:
        if cache.matches_model(sender):
            cache.clear()
            matched = True
    return matched


def clear_all_ttl_caches() -> None:
    """Clear all registered per-process TTL caches (used between tests)."""

    with _registry_lock:
        caches = tuple(_registered_caches)
    for cache in caches:
        cache.clear()
