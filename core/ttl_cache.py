"""TTL caches with model-write invalidation.

``MonotonicTTLCache`` lives in one process.  ``SharedTTLCache`` lives in
``CACHES["default"]`` (Redis in production), so every Gunicorn worker on both
rolling replicas reads the one entry the first of them computed; a model write
invalidates it for all of them at once.  ``TieredTTLCache`` puts a
process-local copy in front of a shared entry, bounded by the shared entry's
compute time.
"""

from __future__ import annotations

import hashlib
import threading
import uuid
from collections.abc import Callable, Hashable, Sequence
from time import monotonic as _monotonic
from time import time as _wall_clock
from typing import Any, Protocol

from django.db.models import Model

DEFAULT_TTL_SECONDS = 5.0


class _InvalidatableCache(Protocol):
    def clear(self) -> None: ...

    def matches_model(self, sender: type[Model]) -> bool: ...

    def invalidate_for_write(self) -> None: ...


_registry_lock = threading.Lock()
_registered_caches: list[_InvalidatableCache] = []


def _matches_model(sender: type[Model], labels: frozenset[str], apps: frozenset[str]) -> bool:
    meta = getattr(sender, "_meta", None)
    if meta is None:
        return False
    return meta.label_lower in labels or meta.app_label in apps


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

    def holds(self, key: K) -> bool:
        """Whether ``key`` has an unexpired value here (``get_or_compute`` would not compute)."""

        with self._lock:
            entry = self._entries.get(key)
        return entry is not None and _monotonic() < entry[0]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def matches_model(self, sender: type[Model]) -> bool:
        return _matches_model(sender, self.invalidated_by_labels, self.invalidated_by_apps)

    def invalidate_for_write(self) -> None:
        self.clear()


#: Generation keys outlive any entry; a lost generation only costs one miss.
_SHARED_GENERATION_TIMEOUT = 7 * 24 * 3600


def _shared_code_version() -> str:
    """Entries hold pickled model rows, so each deployed build keeps its own."""

    from django.conf import settings

    return str(getattr(settings, "SOURCE_SHA", "") or getattr(settings, "VERSION", "") or "dev")[
        :12
    ]


class SharedTTLCache[K: Hashable, V]:
    """Cross-process TTL cache in ``CACHES["default"]`` with write invalidation.

    One read is one ``get_many`` of the cache's generation and the entry; an
    entry stored under an older generation is a miss.  A write to a model in
    ``invalidated_by_labels`` replaces the generation immediately.  (No
    ``on_commit`` hook: write paths pin their own commit callbacks.  A worker
    that recomputes from pre-commit rows while the writer's transaction is
    still open can keep that answer until ``ttl_seconds``.)  The backend
    fails open (``core.cache_backends``): a Redis outage is a miss, never an
    error.  Values must pickle; every read returns a fresh copy, so callers may
    decorate the rows they get back.
    """

    def __init__(
        self,
        name: str,
        *,
        ttl_seconds: float,
        invalidated_by_labels: frozenset[str] = frozenset(),
        invalidated_by_apps: frozenset[str] = frozenset(),
    ) -> None:
        self.name = name
        self.ttl_seconds = ttl_seconds
        self.invalidated_by_labels = invalidated_by_labels
        self.invalidated_by_apps = invalidated_by_apps
        self._local = threading.local()
        with _registry_lock:
            _registered_caches.append(self)

    @staticmethod
    def _backend() -> Any:
        from django.core.cache import caches

        return caches["default"]

    def _generation_key(self) -> str:
        return f"sttl:{self.name}:generation"

    def _entry_key(self, key: K) -> str:
        digest = hashlib.sha256(repr(key).encode()).hexdigest()[:32]
        return f"sttl:{self.name}:{_shared_code_version()}:{digest}"

    def ensure_generation(self) -> None:
        """Seed a non-empty generation token when absent so generation-only checks work."""

        try:
            self._backend().add(
                self._generation_key(), uuid.uuid4().hex, _SHARED_GENERATION_TIMEOUT
            )
        except Exception:
            pass

    def get_or_compute(self, key: K, compute: Callable[[], V]) -> V:
        from core.cache_backends import DeferredCacheValue

        self._local.last_generation = ""
        backend = self._backend()
        generation_key = self._generation_key()
        entry_key = self._entry_key(key)
        found = _take_prefetched(generation_key, entry_key)
        if found is None:
            found = backend.get_many([generation_key, entry_key])
        raw_generation = found.get(generation_key)
        generation = raw_generation if isinstance(raw_generation, str) else ""
        self._local.last_generation = generation
        entry = found.get(entry_key)
        if isinstance(entry, DeferredCacheValue):
            try:
                entry = entry.load()
            except Exception:
                entry = None
        if isinstance(entry, tuple) and len(entry) == 3 and entry[0] == generation:
            if entry[1] == repr(key):
                return entry[2]  # type: ignore[no-any-return]
        value = compute()
        backend.set(entry_key, (generation, repr(key), value), self.ttl_seconds)
        return value

    def get_many_or_compute(self, mapping: dict[K, Callable[[], V]]) -> dict[K, V]:
        """Several keys of this cache in one round trip, computing the misses.

        One ``get_many`` for the cache's generation and every entry (instead
        of one per key), one batched write for the misses.  The backend fails
        open: an outage computes every key without storing.
        """

        if not mapping:
            return {}
        backend = self._backend()
        generation_key = self._generation_key()
        entry_keys = {key: self._entry_key(key) for key in mapping}
        try:
            prefetched_out: dict[K, V] = {}
            prefetched_gen = ""
            first_prefetched = True
            for key in mapping:
                item = _take_prefetched(generation_key, entry_keys[key])
                if not isinstance(item, dict):
                    raise KeyError(key)
                gen = item.get(generation_key) or ""
                if first_prefetched:
                    prefetched_gen = gen
                    first_prefetched = False
                elif gen != prefetched_gen:
                    raise KeyError(key)
                entry = item.get(entry_keys[key])
                if not (
                    isinstance(entry, tuple)
                    and len(entry) == 3
                    and entry[0] == prefetched_gen
                    and entry[1] == repr(key)
                ):
                    raise KeyError(key)
                prefetched_out[key] = entry[2]
        except KeyError:
            pass
        else:
            if len(prefetched_out) == len(mapping):
                return prefetched_out
        try:
            found = backend.get_many([generation_key, *entry_keys.values()])
        except Exception:
            return {key: compute() for key, compute in mapping.items()}
        generation = found.get(generation_key) or ""
        out: dict[K, V] = {}
        missing: list[K] = []
        for key in mapping:
            entry = found.get(entry_keys[key])
            if (
                isinstance(entry, tuple)
                and len(entry) == 3
                and entry[0] == generation
                and entry[1] == repr(key)
            ):
                out[key] = entry[2]
            else:
                missing.append(key)
        for key in missing:
            out[key] = mapping[key]()
        built = {key: out[key] for key in missing}
        if built:
            try:
                import pickle as _pickle

                write = getattr(backend, "set_many_pickled", None)
                items = {
                    entry_keys[key]: (
                        _pickle.dumps(
                            (generation, repr(key), built[key]), _pickle.HIGHEST_PROTOCOL
                        ),
                        int(self.ttl_seconds),
                    )
                    for key in built
                }
                if callable(write):
                    write(items)
                else:
                    backend.set_many(
                        {entry_keys[key]: (generation, repr(key), built[key]) for key in built},
                        self.ttl_seconds,
                    )
            except Exception:
                pass
        return out

    def clear(self) -> None:
        self._backend().set(self._generation_key(), uuid.uuid4().hex, _SHARED_GENERATION_TIMEOUT)

    def generation_dependency(self) -> dict[str, Any]:
        """``{generation key: current value}``: a page rendered from this cache keeps it.

        The anonymous page cache re-checks it on every hit
        (``core.page_cache.PAGE_DEPENDENCIES_ATTR``), so a stored page goes
        stale exactly when an invalidating write replaces the generation.
        """

        key = self._generation_key()
        return {key: self._backend().get(key)}

    def matches_model(self, sender: type[Model]) -> bool:
        return _matches_model(sender, self.invalidated_by_labels, self.invalidated_by_apps)

    def invalidate_for_write(self) -> None:
        self.clear()


_PREFETCH_MEMO_KEY = "core.ttl_cache:prefetched"


def _drop_locally_held(
    entries: Sequence[tuple[SharedTTLCache[Any, Any], Hashable]],
) -> list[tuple[SharedTTLCache[Any, Any], Hashable]]:
    """Entries whose Tiered wrapper already holds the key locally.

    A Tiered ``get_or_compute`` serves a held key from the process copy with
    no shared read. Prefetching it still costs half a shared ``get_many`` on
    every warm render, so warm event/person pages paid a Redis round trip for
    stamps they never needed from Redis.
    """

    with _registry_lock:
        tiered = [cache for cache in _registered_caches if isinstance(cache, TieredTTLCache)]
    if not tiered:
        return list(entries)
    by_shared: dict[int, list[TieredTTLCache[Any, Any]]] = {}
    for wrapper in tiered:
        by_shared.setdefault(id(wrapper._shared), []).append(wrapper)
    kept: list[tuple[SharedTTLCache[Any, Any], Hashable]] = []
    for cache, key in entries:
        wrappers = by_shared.get(id(cache), ())
        if any(wrapper.holds(key) for wrapper in wrappers):
            continue
        kept.append((cache, key))
    return kept


def prefetch_shared_entries(entries: Sequence[tuple[SharedTTLCache[Any, Any], Hashable]]) -> None:
    """Read several shared entries for this request in one round trip.

    Every HTML render reads the site announcement and the masthead
    navigation, each a ``SharedTTLCache`` behind a 5 s process-local copy.
    When both copies have lapsed (most renders on a quiet worker) the two
    reads were two Redis round trips; read together they are one (intake
    fa3ac061).  Each ``get_or_compute`` of a listed entry later in the same
    request takes its prefetched answer once; outside a request this does
    nothing.
    """

    from core.db_router import request_has_written
    from core.request_cache import current_memo

    memo = current_memo()
    if memo is None or not entries:
        return
    # Skip entries a Tiered wrapper already holds locally: their
    # ``get_or_compute`` serves the process copy with no shared read, so
    # prefetching them wastes a Redis round trip on every warm render.
    entries = _drop_locally_held(entries)
    if not entries:
        return
    held = memo.setdefault(_PREFETCH_MEMO_KEY, {})
    pairs = [(cache._generation_key(), cache._entry_key(key)) for cache, key in entries]
    missing = pairs if request_has_written() else [pair for pair in pairs if pair not in held]
    if not missing:
        return
    try:
        found = SharedTTLCache._backend().get_many([key for pair in missing for key in pair])
    except Exception:  # The backend fails open; anything else reads one by one.
        return
    for pair in missing:
        held[pair] = {name: found[name] for name in pair if name in found}


def _take_prefetched(generation_key: str, entry_key: str) -> dict[str, Any] | None:
    """The prefetched ``get_many`` answer for this entry, handed out once, else ``None``."""

    from core.request_cache import current_memo

    memo = current_memo()
    held = memo.get(_PREFETCH_MEMO_KEY) if memo is not None else None
    if not held:
        return None
    return held.pop((generation_key, entry_key), None)  # type: ignore[no-any-return]


#: How long one worker's computation serves every worker when no listed
#: model is written (see ``TieredTTLCache``).
TIERED_SHARED_TTL_SECONDS = 60.0


class TieredTTLCache[K: Hashable, V]:
    """A process-local copy in front of one :class:`SharedTTLCache` entry.

    Built for the catalogue's stamp aggregates (intake 81894e85).  With only
    ``MonotonicTTLCache`` every Gunicorn worker on both replicas re-ran them
    once its own five seconds lapsed, and a worker serves few enough requests
    that most renders found its stamps expired: nine aggregates on the standby,
    12-16 statements instead of 3 for an event page.  A shared entry living
    only five seconds did not help either: off-peak traffic left it valid
    13 seconds a minute.

    So the two tiers have different jobs:

    * the local copy lives ``ttl_seconds`` (5 s, as before), so a write that
      sends a model signal -- which replaces the shared generation at once and
      again when its transaction commits -- reaches every worker within that
      time, exactly the old bound;
    * the shared entry lives ``shared_ttl_seconds`` (60 s) and is recomputed
      by one worker for all of them.  That TTL is only the backstop for a
      write that sends no signal (a queryset ``update()``), which the old
      cache bounded at 5 s; the anonymous page cache already serves such a
      write's pages for up to an hour.

    The second, on-commit generation bump keeps a worker that recomputed from
    pre-commit rows while the writer's transaction was still open from
    pinning that answer for the shared TTL.  A Redis outage is a shared miss,
    so the worker computes locally exactly as before.
    """

    def __init__(
        self,
        name: str,
        *,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        shared_ttl_seconds: float = TIERED_SHARED_TTL_SECONDS,
        invalidated_by_labels: frozenset[str] = frozenset(),
        invalidated_by_apps: frozenset[str] = frozenset(),
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self.shared_ttl_seconds = shared_ttl_seconds
        self.invalidated_by_labels = invalidated_by_labels
        self.invalidated_by_apps = invalidated_by_apps
        self._lock = threading.Lock()
        self._entries: dict[K, tuple[float, V]] = {}
        self._generation_entries: dict[K, tuple[str, str, float, V]] = {}
        # Registers itself, so a matching write bumps the shared generation.
        self._shared: SharedTTLCache[K, tuple[float, V]] = SharedTTLCache(
            name,
            ttl_seconds=shared_ttl_seconds,
            invalidated_by_labels=invalidated_by_labels,
            invalidated_by_apps=invalidated_by_apps,
        )
        with _registry_lock:
            _registered_caches.append(self)

    def holds(self, key: K) -> bool:
        """Whether ``key`` has an unexpired process-local copy."""

        with self._lock:
            entry = self._entries.get(key)
        return entry is not None and _monotonic() < entry[0]

    def has_generation_entry(self, key: K) -> bool:
        """Whether ``key`` has a retained generation-stamped copy eligible for refresh."""

        code_version = _shared_code_version()
        now_wall = _wall_clock()
        with self._lock:
            retained = self._generation_entries.get(key)
        return (
            retained is not None
            and retained[0] == code_version
            and bool(retained[1])
            and now_wall < retained[2]
        )

    def refresh_if_generation_matches(self, key: K, live_generation: Any) -> bool:
        """Extend the local copy without unpickling when ``live_generation`` matches."""

        if not isinstance(live_generation, str) or not live_generation:
            return False
        code_version = _shared_code_version()
        now_wall = _wall_clock()
        with self._lock:
            retained = self._generation_entries.get(key)
            if (
                retained is None
                or retained[0] != code_version
                or retained[1] != live_generation
                or now_wall >= retained[2]
            ):
                return False
            keep = min(self.ttl_seconds, retained[2] - now_wall)
            if keep <= 0:
                return False
            self._entries[key] = (_monotonic() + keep, retained[3])
            return True

    def get_or_compute(self, key: K, compute: Callable[[], V]) -> V:
        with self._lock:
            entry = self._entries.get(key)
        if entry is not None and _monotonic() < entry[0]:
            return entry[1]

        def stamped() -> tuple[float, V]:
            return (_wall_clock(), compute())

        computed_at, value = self._shared.get_or_compute(key, stamped)
        generation = getattr(self._shared._local, "last_generation", "")
        now_wall = _wall_clock()
        shared_expires_at = computed_at + self.shared_ttl_seconds
        shared_left = self.shared_ttl_seconds - max(0.0, now_wall - computed_at)
        keep = min(self.ttl_seconds, shared_left)
        if keep > 0:
            code_version = _shared_code_version()
            with self._lock:
                self._entries[key] = (_monotonic() + keep, value)
                if isinstance(generation, str) and generation:
                    self._generation_entries[key] = (
                        code_version,
                        generation,
                        shared_expires_at,
                        value,
                    )
        return value

    def clear(self) -> None:
        """Drop this process's copies (the shared tier is registered on its own)."""

        with self._lock:
            self._entries.clear()
            self._generation_entries.clear()

    def matches_model(self, sender: type[Model]) -> bool:
        return _matches_model(sender, self.invalidated_by_labels, self.invalidated_by_apps)

    def invalidate_for_write(self) -> None:
        self.clear()
        try:
            from django.db import transaction

            def after_commit() -> None:
                self.clear()
                self._shared.clear()

            # Runs at once outside a transaction.
            transaction.on_commit(after_commit)
        except Exception:  # The immediate bump above already happened.
            pass


def invalidate_ttl_caches_for_model(sender: type[Model]) -> bool:
    """Clear every registered TTL cache that depends on ``sender``.

    Returns ``True`` when at least one cache matched ``sender``.
    """

    with _registry_lock:
        caches = tuple(_registered_caches)
    matched = False
    for cache in caches:
        if cache.matches_model(sender):
            cache.invalidate_for_write()
            matched = True
    return matched


def clear_all_ttl_caches() -> None:
    """Clear all registered TTL caches, shared ones included (used between tests)."""

    with _registry_lock:
        caches = tuple(_registered_caches)
    for cache in caches:
        cache.clear()
