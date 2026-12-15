"""Fail-open Redis cache backend and CACHES settings builder.

Production shares ``CACHES["default"]`` and ``CACHES["anonymous_pages"]`` over
a local Redis instance on the Coolify network so Gunicorn workers across both
rolling replicas share cached pages and aggregates without paying Postgres
WireGuard round-trips or duplicating per-worker LocMemCache memory.

A cache outage must never break a request or a writer: every Redis operation
uses short bounded socket timeouts and catches ``RedisError`` / ``OSError``
to fail open with a rate-limited warning.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Set as AbstractSet
from typing import Any, cast
from urllib.parse import urlsplit, urlunsplit

from django.core.cache.backends.base import DEFAULT_TIMEOUT
from django.core.cache.backends.redis import RedisCache
from django.core.exceptions import ImproperlyConfigured
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError
from redis.retry import Retry

logger = logging.getLogger(__name__)

DEFAULT_SOCKET_CONNECT_TIMEOUT = 0.5
DEFAULT_SOCKET_TIMEOUT = 0.5
DEFAULT_HEALTH_CHECK_INTERVAL = 30
#: The fail-open caches send no PING before a command on a connection idle
#: for a while, and no ``CLIENT SETINFO`` pair when they open one (intake
#: fa3ac061).  Production serves 2 replicas x 4 workers x 2 threads, each
#: thread with its own pools, at about one request every 30 s per thread, so
#: the 30 s health check prefixed most cache reads with a PING: traced live
#: on 12 Dec 2026, an anonymous lesson miss issuing 3-4 cache commands
#: logged 5-7 Redis round trips (``cache_n``).  The server never closes an
#: idle client (``timeout 0``); a connection that did break is retried once
#: on a fresh one instead (``FailOpenRedisCache``).
FAIL_OPEN_HEALTH_CHECK_INTERVAL = 0
_OUTAGE_LOG_INTERVAL_SECONDS = 30.0
_ALLOWED_REDIS_SCHEMES = frozenset({"redis", "rediss", "unix"})
MANAGEMENT_RATE_CACHE_ALIAS = "management_rate"


# Django stores integer counts as decimal bytes. Keep the existing expiry
# on every warm hit, including counts seeded by older workers during rollout.
_INCR_FIXED_WINDOW_SCRIPT = """
if redis.call('SET', KEYS[1], 1, 'EX', ARGV[1], 'NX') then
  return 1
end
return redis.call('INCR', KEYS[1])
"""

#: Stores every (key, value, seconds) triple it is given in one command: one
#: round trip for any number of entries, each with its own lifetime.
_SET_MANY_WITH_TTLS_SCRIPT = """
for index, key in ipairs(KEYS) do
  redis.call('SET', key, ARGV[2 * index - 1], 'EX', ARGV[2 * index])
end
return #KEYS
"""

#: Sets only the keys that are absent (``SET ... NX EX``), returning one flag
#: per key: one round trip for any number of seed writes, each with its own
#: lifetime.  Generation seeding on a cold cache used to be one ``ADD`` round
#: trip per missing token (six for the page cache); this is one ``EVAL``.
_ADD_MANY_NX_SCRIPT = """
local results = {}
for index, key in ipairs(KEYS) do
  if redis.call('SET', key, ARGV[2 * index - 1], 'EX', ARGV[2 * index], 'NX') then
    results[index] = 1
  else
    results[index] = 0
  end
end
return results
"""

#: The rolling-window recent-path mark in one command: the ``ZADD`` (newest
#: visit wins), the trim of entries older than the window and the key expiry.
#: The pipeline this replaces sent three commands (three ``cache_n`` reads);
#: this is one ``EVAL`` and one round trip on the production link.
_RECORD_RECENT_PATH_SCRIPT = """
redis.call('ZADD', KEYS[1], 'GT', ARGV[1], ARGV[2])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[3])
redis.call('EXPIRE', KEYS[1], ARGV[4])
return 1
"""

# Same write as set_many_pickled, plus the recent-path mark. Redis runs
# both in one request, including the zset trim and expiry.
_STORE_PAGE_AND_RECORD_PATH_SCRIPT = """
local path_index = #KEYS
local offset = 2 * (path_index - 1)
for index = 1, path_index - 1 do
  redis.call('SET', KEYS[index], ARGV[2 * index - 1], 'EX', ARGV[2 * index])
end
redis.call('ZADD', KEYS[path_index], 'GT', ARGV[offset + 1], ARGV[offset + 2])
redis.call('ZREMRANGEBYSCORE', KEYS[path_index], '-inf', ARGV[offset + 3])
redis.call('EXPIRE', KEYS[path_index], ARGV[offset + 4])
return path_index - 1
"""


class DeferredCacheValue:
    """Raw serialized bytes from ``FailOpenRedisCache.get_many(..., deferred_keys=...)``.

    Lets a batched ``MGET`` piggyback a large fallback payload (such as a
    member's ``LearnerState``) without unpickling it when the primary cache key
    in the same ``MGET`` hits.
    """

    __slots__ = ("_blob", "_serializer")

    def __init__(self, blob: Any, serializer: Any) -> None:
        self._blob = blob
        self._serializer = serializer

    def load(self) -> Any:
        return self._serializer.loads(self._blob)


class FailOpenRedisCache(RedisCache):
    """Django RedisCache that degrades cleanly to cache misses on Redis outage."""

    supports_deferred_get_many = True

    def __init__(self, server: str, params: dict[str, Any]) -> None:
        normalized = dict(params)
        options = dict(normalized.get("OPTIONS") or {})
        options.setdefault("socket_connect_timeout", DEFAULT_SOCKET_CONNECT_TIMEOUT)
        options.setdefault("socket_timeout", DEFAULT_SOCKET_TIMEOUT)
        options.setdefault("retry_on_timeout", False)
        options.setdefault("health_check_interval", FAIL_OPEN_HEALTH_CHECK_INTERVAL)
        if not options["health_check_interval"]:
            # A dropped connection: reconnect and send the command once more.
            # Timeouts are not retried (``retry_on_timeout`` stays off).
            options.setdefault(
                "retry", Retry(NoBackoff(), 1, supported_errors=(RedisConnectionError,))
            )
            options.setdefault("retry_on_error", [RedisConnectionError])
        options.setdefault("lib_name", None)
        options.setdefault("lib_version", None)
        normalized["OPTIONS"] = options
        self._last_outage_log_at = 0.0
        super().__init__(server, normalized)

    def _warn_outage(self, operation: str, exc: Exception) -> None:
        now = time.monotonic()
        if now - self._last_outage_log_at < _OUTAGE_LOG_INTERVAL_SECONDS:
            return
        self._last_outage_log_at = now
        logger.warning(
            "redis_cache_fail_open operation=%s exception_type=%s",
            operation,
            type(exc).__name__,
        )

    def get(self, key: Any, default: Any = None, version: int | None = None) -> Any:
        try:
            return super().get(key, default=default, version=version)
        except (RedisError, OSError) as exc:
            self._warn_outage("get", exc)
            return default

    def set(
        self,
        key: Any,
        value: Any,
        timeout: float | None = DEFAULT_TIMEOUT,
        version: int | None = None,
    ) -> None:
        try:
            super().set(key, value, timeout=timeout, version=version)
        except (RedisError, OSError) as exc:
            self._warn_outage("set", exc)

    def add(
        self,
        key: Any,
        value: Any,
        timeout: float | None = DEFAULT_TIMEOUT,
        version: int | None = None,
    ) -> bool:
        try:
            return bool(super().add(key, value, timeout=timeout, version=version))
        except (RedisError, OSError) as exc:
            self._warn_outage("add", exc)
            return False

    def delete(self, key: Any, version: int | None = None) -> bool:
        try:
            return bool(super().delete(key, version=version))
        except (RedisError, OSError) as exc:
            self._warn_outage("delete", exc)
            return False

    def get_many(
        self,
        keys: Any,
        version: int | None = None,
        *,
        deferred_keys: AbstractSet[str] = frozenset(),
    ) -> dict[str, Any]:
        if not deferred_keys:
            try:
                return super().get_many(keys, version=version)
            except (RedisError, OSError) as exc:
                self._warn_outage("get_many", exc)
                return {}
        try:
            key_map = {self.make_and_validate_key(key, version=version): key for key in keys}
            if not key_map:
                return {}
            cache_client = cast(Any, self)._cache
            client = cache_client.get_client(None)
            serializer = cache_client._serializer
            namespaced = list(key_map.keys())
            raw_values = client.mget(namespaced)
            out: dict[str, Any] = {}
            for ns_key, raw in zip(namespaced, raw_values, strict=False):
                if raw is None:
                    continue
                orig_key = key_map[ns_key]
                if orig_key in deferred_keys:
                    out[orig_key] = DeferredCacheValue(raw, serializer)
                else:
                    out[orig_key] = serializer.loads(raw)
            return out
        except (RedisError, OSError) as exc:
            self._warn_outage("get_many", exc)
            return {}

    def set_many(
        self,
        data: dict[str, Any],
        timeout: float | None = DEFAULT_TIMEOUT,
        version: int | None = None,
    ) -> list[str]:
        try:
            return list(super().set_many(data, timeout=timeout, version=version))
        except (RedisError, OSError) as exc:
            self._warn_outage("set_many", exc)
            return list(data)

    def set_many_pickled(
        self,
        items: dict[str, tuple[bytes, int]],
        *,
        recent_path: tuple[str, str, float, int] | None = None,
    ) -> None:
        """Store ``{key: (pickled value, seconds)}`` in one round trip (intake fa3ac061).

        Django's ``set_many`` is a transaction of ``MSET`` plus one ``EXPIRE``
        per key, with a single lifetime for all of them; this is one ``EVAL``.
        The values are ``pickle.dumps`` bytes, which ``get``/``get_many`` read
        back exactly as values ``set`` stored (Django's Redis serializer
        unpickles anything that is not a plain integer).
        """

        if not items:
            return
        keys: list[str] = []
        arguments: list[Any] = []
        for key, (blob, seconds) in items.items():
            keys.append(self.make_and_validate_key(key))
            arguments.extend((blob, max(1, int(seconds))))
        script = _SET_MANY_WITH_TTLS_SCRIPT
        if recent_path is not None:
            key, path, now, window = recent_path
            keys.append(self.make_and_validate_key(key))
            arguments.extend((repr(now), path, repr(now - window), window))
            script = _STORE_PAGE_AND_RECORD_PATH_SCRIPT
        try:
            client = cast(Any, self)._cache.get_client(keys[0], write=True)
            client.eval(script, len(keys), *keys, *arguments)
        except (RedisError, OSError) as exc:
            self._warn_outage("set_many_pickled", exc)

    def add_many_nx(self, items: dict[str, tuple[Any, int]]) -> dict[str, bool]:
        """Set only the absent ``{key: (value, seconds)}`` in one round trip.

        One ``EVAL`` of ``SET ... NX EX`` per key (``_ADD_MANY_NX_SCRIPT``),
        returning per key whether this caller won the seed.  Values go
        through the backend's serializer, so a later ``get`` reads back
        exactly what ``set``/``add`` would have stored.  A backend outage
        reports every key as lost (``False``); the caller re-reads.
        """

        if not items:
            return {}
        namespaced: list[str] = []
        arguments: list[Any] = []
        ordered = list(items.items())
        for key, (value, seconds) in ordered:
            namespaced.append(self.make_and_validate_key(key))
            try:
                blob = cast(Any, self)._cache._serializer.dumps(value)
            except Exception:
                # Not serializable here: report lost; the caller re-reads.
                blob = b""
            arguments.extend((blob, max(1, int(seconds))))
        try:
            client = cast(Any, self)._cache.get_client(namespaced[0], write=True)
            results = client.eval(_ADD_MANY_NX_SCRIPT, len(namespaced), *namespaced, *arguments)
        except (RedisError, OSError) as exc:
            self._warn_outage("add_many_nx", exc)
            return {key: False for key, _ in ordered}
        except Exception as exc:  # Serialization or client shape: fail open.
            self._warn_outage("add_many_nx", exc)
            return {key: False for key, _ in ordered}
        try:
            flags = list(results or [])
        except TypeError:
            flags = []
        out: dict[str, bool] = {}
        for index, (key, _) in enumerate(ordered):
            out[key] = bool(flags[index]) if index < len(flags) else False
        return out

    def record_recent_path(self, key: str, path: str, now: float, window: int) -> None:
        """Keep the latest visit time for each public path in a rolling window."""
        namespaced = self.make_and_validate_key(key)
        try:
            client = cast(Any, self)._cache.get_client(namespaced, write=True)
            client.eval(
                _RECORD_RECENT_PATH_SCRIPT,
                1,
                namespaced,
                repr(float(now)),
                path,
                repr(float(now) - float(window)),
                int(window),
            )
        except (RedisError, OSError) as exc:
            self._warn_outage("record_recent_path", exc)

    def recent_paths(self, key: str, since: float) -> list[str]:
        """Public paths last visited since the cutoff, most recent first."""
        key = self.make_and_validate_key(key)
        try:
            client = cast(Any, self)._cache.get_client(key, write=False)
            paths = client.zrevrangebyscore(key, "+inf", since)
        except (RedisError, OSError) as exc:
            self._warn_outage("recent_paths", exc)
            return []
        return [path.decode() for path in paths]

    def delete_many(self, keys: Any, version: int | None = None) -> None:
        try:
            super().delete_many(keys, version=version)
        except (RedisError, OSError) as exc:
            self._warn_outage("delete_many", exc)

    def has_key(self, key: Any, version: int | None = None) -> bool:
        try:
            return bool(super().has_key(key, version=version))
        except (RedisError, OSError) as exc:
            self._warn_outage("has_key", exc)
            return False

    def touch(
        self,
        key: Any,
        timeout: float | None = DEFAULT_TIMEOUT,
        version: int | None = None,
    ) -> bool:
        try:
            return bool(super().touch(key, timeout=timeout, version=version))
        except (RedisError, OSError) as exc:
            self._warn_outage("touch", exc)
            return False

    def incr_fixed_window(self, key: str, remaining: int) -> int:
        """Charge a window-specific key in one round trip. Return zero on outage."""
        if remaining < 1:
            raise ValueError("A fixed window needs a positive lifetime")
        namespaced = self.make_and_validate_key(key)
        try:
            client = cast(Any, self)._cache.get_client(namespaced, write=True)
            return int(client.eval(_INCR_FIXED_WINDOW_SCRIPT, 1, namespaced, remaining))
        except (RedisError, OSError) as exc:
            self._warn_outage("incr_fixed_window", exc)
            return 0

    def incr(self, key: Any, delta: int = 1, version: int | None = None) -> int:
        try:
            return int(super().incr(key, delta=delta, version=version))
        except (RedisError, OSError) as exc:
            self._warn_outage("incr", exc)
            return 0

    def clear(self) -> None:
        try:
            super().clear()
        except (RedisError, OSError) as exc:
            self._warn_outage("clear", exc)

    def close(self, **kwargs: Any) -> None:
        try:
            super().close(**kwargs)
        except (RedisError, OSError) as exc:
            self._warn_outage("close", exc)


def _validate_redis_url(name: str, raw: str) -> str:
    url = raw.strip()
    if any(ch.isspace() for ch in url):
        raise ImproperlyConfigured(f"Invalid {name}: whitespace is not allowed")
    parsed = urlsplit(url)
    if parsed.scheme not in _ALLOWED_REDIS_SCHEMES:
        raise ImproperlyConfigured(f"Invalid {name}: unsupported scheme")
    if parsed.scheme in {"redis", "rediss"} and not parsed.hostname:
        raise ImproperlyConfigured(f"Invalid {name}: missing host")
    return url


def _derive_anonymous_pages_redis_url(default_url: str) -> str:
    """Use Redis DB 1 for anonymous_pages when default uses DB 0 or no DB."""

    parsed = urlsplit(default_url)
    if parsed.scheme not in {"redis", "rediss"}:
        return default_url
    if parsed.path in {"", "/", "/0"}:
        return urlunsplit((parsed.scheme, parsed.netloc, "/1", parsed.query, parsed.fragment))
    return default_url


def _redis_cache_entry(location: str, *, key_prefix: str) -> dict[str, Any]:
    return {
        "BACKEND": "core.cache_backends.FailOpenRedisCache",
        "LOCATION": location,
        "KEY_PREFIX": key_prefix,
        "OPTIONS": {
            "socket_connect_timeout": DEFAULT_SOCKET_CONNECT_TIMEOUT,
            "socket_timeout": DEFAULT_SOCKET_TIMEOUT,
            "retry_on_timeout": False,
            "health_check_interval": FAIL_OPEN_HEALTH_CHECK_INTERVAL,
        },
    }


def cache_configuration(
    *,
    default_redis_url: str = "",
    anonymous_pages_redis_url: str = "",
    environment: str = "local",
) -> dict[str, dict[str, Any]]:
    """Build Django's ``CACHES`` setting from optional Redis URLs.

    When ``CACHE_REDIS_URL`` is unset, ``default`` stays ``LocMemCache`` and
    ``anonymous_pages`` stays ``DatabaseCache`` on ``django_anonymous_page_cache``
    so local development and tests need no Redis server.
    """

    default_url = (
        _validate_redis_url("CACHE_REDIS_URL", default_redis_url)
        if default_redis_url.strip()
        else ""
    )
    anon_url = (
        _validate_redis_url("ANONYMOUS_PAGE_CACHE_REDIS_URL", anonymous_pages_redis_url)
        if anonymous_pages_redis_url.strip()
        else (_derive_anonymous_pages_redis_url(default_url) if default_url else "")
    )

    default_cache: dict[str, Any] = (
        _redis_cache_entry(default_url, key_prefix=f"dtc:{environment}:default")
        if default_url
        else {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    )
    anonymous_pages_cache: dict[str, Any] = (
        _redis_cache_entry(anon_url, key_prefix=f"dtc:{environment}:anonymous_pages")
        if anon_url
        else {
            "BACKEND": "django.core.cache.backends.db.DatabaseCache",
            "LOCATION": "django_anonymous_page_cache",
            "OPTIONS": {"max_entries": 10000, "CULL_FREQUENCY": 3},
        }
    )
    # Management API rate counters and verified-credential markers (intake
    # cc786590).  Plain RedisCache, not fail-open: the caller must see an
    # outage so it can fall back to the database limiter instead of admitting
    # everything.  Same Redis database as ``default``, own key prefix.
    management_rate_cache: dict[str, Any] = (
        {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": default_url,
            "KEY_PREFIX": f"dtc:{environment}:management_rate",
            "OPTIONS": {
                "socket_connect_timeout": DEFAULT_SOCKET_CONNECT_TIMEOUT,
                "socket_timeout": DEFAULT_SOCKET_TIMEOUT,
                "retry_on_timeout": False,
                "health_check_interval": DEFAULT_HEALTH_CHECK_INTERVAL,
            },
        }
        if default_url
        else {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "management-rate",
        }
    )
    return {
        "default": default_cache,
        "anonymous_pages": anonymous_pages_cache,
        MANAGEMENT_RATE_CACHE_ALIAS: management_rate_cache,
    }
