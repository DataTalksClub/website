"""Tests for fail-open Redis cache backend and CACHES configuration."""

from __future__ import annotations

from typing import Any, cast
from unittest import mock
from unittest.mock import patch

from django.core.cache.backends.redis import RedisCache
from django.core.exceptions import ImproperlyConfigured
from django.http import HttpResponse
from django.test import SimpleTestCase, TestCase, override_settings
from redis.exceptions import ConnectionError as RedisConnectionError

from core.cache_backends import (
    DEFAULT_SOCKET_CONNECT_TIMEOUT,
    DEFAULT_SOCKET_TIMEOUT,
    FailOpenRedisCache,
    cache_configuration,
)
from core.page_cache import cache_generation, cached_response, store_response


class CacheConfigurationTests(SimpleTestCase):
    def test_defaults_without_redis_url(self) -> None:
        config = cache_configuration(environment="local")
        self.assertEqual(
            config["default"]["BACKEND"],
            "django.core.cache.backends.locmem.LocMemCache",
        )
        self.assertEqual(
            config["anonymous_pages"]["BACKEND"],
            "django.core.cache.backends.db.DatabaseCache",
        )
        self.assertEqual(config["anonymous_pages"]["LOCATION"], "django_anonymous_page_cache")

    def test_redis_url_configures_both_caches_with_separate_dbs_and_prefixes(self) -> None:
        config = cache_configuration(
            default_redis_url="redis://website-redis:6379/0",
            environment="production",
        )
        self.assertEqual(config["default"]["BACKEND"], "core.cache_backends.FailOpenRedisCache")
        self.assertEqual(config["default"]["LOCATION"], "redis://website-redis:6379/0")
        self.assertEqual(config["default"]["KEY_PREFIX"], "dtc:production:default")
        self.assertEqual(
            config["default"]["OPTIONS"]["socket_connect_timeout"],
            DEFAULT_SOCKET_CONNECT_TIMEOUT,
        )
        self.assertEqual(
            config["default"]["OPTIONS"]["socket_timeout"],
            DEFAULT_SOCKET_TIMEOUT,
        )
        self.assertEqual(
            config["anonymous_pages"]["BACKEND"],
            "core.cache_backends.FailOpenRedisCache",
        )
        self.assertEqual(config["anonymous_pages"]["LOCATION"], "redis://website-redis:6379/1")
        self.assertEqual(config["anonymous_pages"]["KEY_PREFIX"], "dtc:production:anonymous_pages")

    def test_explicit_anonymous_pages_redis_url_is_respected(self) -> None:
        config = cache_configuration(
            default_redis_url="redis://website-redis:6379/2",
            anonymous_pages_redis_url="redis://website-redis:6379/3",
            environment="production",
        )
        self.assertEqual(config["default"]["LOCATION"], "redis://website-redis:6379/2")
        self.assertEqual(config["anonymous_pages"]["LOCATION"], "redis://website-redis:6379/3")

    def test_invalid_redis_url_fails_closed_without_leaking_secret(self) -> None:
        secret = "super-secret-redis-password"
        for bad_url in (
            f"http://:{secret}@redis:6379/0",
            f"redis://:{secret}@/0",
            f"redis://:{secret}@redis:6379/0 extra",
        ):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(ImproperlyConfigured) as ctx:
                    cache_configuration(default_redis_url=bad_url, environment="production")
                self.assertNotIn(secret, str(ctx.exception))


class FailOpenRedisCacheTests(SimpleTestCase):
    def _backend(self) -> FailOpenRedisCache:
        return FailOpenRedisCache(
            "redis://127.0.0.1:6399/0",
            {"KEY_PREFIX": "dtc:test", "OPTIONS": {"socket_timeout": 0.1}},
        )

    def test_fixed_window_uses_one_namespaced_write_for_cold_and_warm_hits(self) -> None:
        backend = self._backend()
        client = mock.Mock()
        client.eval.side_effect = [1, 2001]
        key = "qna:public-rate:example:42"
        namespaced = backend.make_and_validate_key(key)
        with patch.object(cast(Any, backend)._cache, "get_client", return_value=client) as get:
            self.assertEqual(backend.incr_fixed_window(key, 180), 1)
            self.assertEqual(backend.incr_fixed_window(key, 10), 2001)
        self.assertEqual(get.call_args_list, [mock.call(namespaced, write=True)] * 2)
        self.assertEqual(
            client.method_calls,
            [mock.call.eval(mock.ANY, 1, namespaced, ttl) for ttl in (180, 10)],
        )

    def test_fixed_window_outage_returns_zero_and_invalid_lifetime_never_writes(self) -> None:
        backend = self._backend()
        client = mock.Mock()
        client.eval.side_effect = RedisConnectionError("down")
        with patch.object(cast(Any, backend)._cache, "get_client", return_value=client) as get:
            with self.assertRaises(ValueError):
                backend.incr_fixed_window("key", 0)
            get.assert_not_called()
            self.assertEqual(backend.incr_fixed_window("key", 5), 0)
            get.side_effect = OSError("network unreachable")
            self.assertEqual(backend.incr_fixed_window("key", 5), 0)
        client.eval.assert_called_once()

    def test_all_operations_fail_open_on_redis_error(self) -> None:
        backend: Any = self._backend()
        error = RedisConnectionError("connection refused")
        with patch.object(backend._cache, "get", side_effect=error):
            self.assertEqual(backend.get("k", default="fallback"), "fallback")
        with patch.object(backend._cache, "set", side_effect=error):
            backend.set("k", "v")
        with patch.object(backend._cache, "add", side_effect=error):
            self.assertFalse(backend.add("k", "v"))
        with patch.object(backend._cache, "delete", side_effect=error):
            self.assertFalse(backend.delete("k"))
        with patch.object(backend._cache, "get_many", side_effect=error):
            self.assertEqual(backend.get_many(["k1", "k2"]), {})
        with patch.object(backend._cache, "set_many", side_effect=error):
            self.assertEqual(backend.set_many({"k1": 1, "k2": 2}), ["k1", "k2"])
        with patch.object(backend._cache, "delete_many", side_effect=error):
            backend.delete_many(["k1"])
        with patch.object(backend._cache, "has_key", side_effect=error):
            self.assertFalse(backend.has_key("k"))
        with patch.object(backend._cache, "touch", side_effect=error):
            self.assertFalse(backend.touch("k", 60))
        with patch.object(backend._cache, "incr", side_effect=error):
            self.assertEqual(backend.incr("k"), 0)
        with patch.object(backend._cache, "clear", side_effect=error):
            backend.clear()
        with patch.object(RedisCache, "close", side_effect=error):
            backend.close()
        with patch.object(backend._cache, "get", side_effect=OSError("network unreachable")):
            self.assertEqual(backend.get("k", default="fallback"), "fallback")


class FailOpenRedisConnectionTests(SimpleTestCase):
    """No PING or CLIENT SETINFO round trips; a dropped connection is retried once.

    Traced live on 12 Dec 2026 (intake fa3ac061): the 30 s health check and
    the connection handshake turned an anonymous lesson miss's 3-4 cache
    commands into 5-7 logged Redis round trips.
    """

    def _connection_kwargs(self, **options: Any) -> dict[str, Any]:
        backend: Any = FailOpenRedisCache(
            "redis://127.0.0.1:6399/0", {"KEY_PREFIX": "dtc:test", "OPTIONS": options}
        )
        return backend._cache._get_connection_pool(write=False).connection_kwargs

    def test_no_health_check_ping_and_no_client_setinfo(self) -> None:
        kwargs = self._connection_kwargs()
        self.assertEqual(kwargs["health_check_interval"], 0)
        self.assertIsNone(kwargs["lib_name"])
        self.assertIsNone(kwargs["lib_version"])

    def test_a_dropped_connection_is_retried_once_and_a_timeout_is_not(self) -> None:
        from redis.connection import Connection
        from redis.exceptions import TimeoutError as RedisTimeoutError

        connection = Connection(**self._connection_kwargs())
        self.assertEqual(connection.retry._retries, 1)
        self.assertIn(RedisConnectionError, connection.retry._supported_errors)
        self.assertNotIn(RedisTimeoutError, connection.retry._supported_errors)

    def test_an_explicit_health_check_keeps_the_old_behaviour(self) -> None:
        kwargs = self._connection_kwargs(health_check_interval=30)
        self.assertEqual(kwargs["health_check_interval"], 30)
        self.assertNotIn("retry", kwargs)


class BatchWriterTests(SimpleTestCase):
    """``add_many_nx`` and ``record_recent_path`` send one ``EVAL`` and fail open."""

    def _backend(self) -> FailOpenRedisCache:
        return FailOpenRedisCache("redis://127.0.0.1:1/0", {})

    def test_add_many_nx_sets_only_absent_keys_in_one_eval(self) -> None:
        import pickle

        backend = self._backend()
        client = mock.Mock()
        client.eval.return_value = [1, 0]
        with mock.patch.object(cast(Any, backend)._cache, "get_client", return_value=client):
            won = backend.add_many_nx({"a": ("va", 60), "b": ("vb", 3600)})
        self.assertEqual(won, {"a": True, "b": False})
        client.eval.assert_called_once()
        args = client.eval.call_args.args
        self.assertEqual(args[1], 2)
        self.assertEqual(
            args[2:4],
            (backend.make_and_validate_key("a"), backend.make_and_validate_key("b")),
        )
        # Values go through the backend serializer, so ``get`` reads them back.
        serializer = cast(Any, backend)._cache._serializer
        self.assertEqual(serializer.loads(args[4]), "va")
        self.assertEqual(args[5], 60)
        self.assertEqual(pickle.loads(args[6]), "vb")
        self.assertEqual(args[7], 3600)

    def test_add_many_nx_fails_open(self) -> None:
        from redis.exceptions import ConnectionError as RedisConnectionError

        backend = self._backend()
        client = mock.Mock()
        client.eval.side_effect = RedisConnectionError("down")
        with mock.patch.object(cast(Any, backend)._cache, "get_client", return_value=client):
            self.assertEqual(backend.add_many_nx({"a": ("v", 60)}), {"a": False})
        self.assertEqual(backend.add_many_nx({}), {})

    def test_record_recent_path_is_one_eval(self) -> None:
        backend = self._backend()
        client = mock.Mock()
        with mock.patch.object(cast(Any, backend)._cache, "get_client", return_value=client):
            backend.record_recent_path("recent-key", "/courses/projects", 1000.0, 86400)
        client.eval.assert_called_once()
        args = client.eval.call_args.args
        self.assertEqual(args[1], 1)
        self.assertEqual(args[2], backend.make_and_validate_key("recent-key"))
        client.eval.side_effect = OSError("network unreachable")
        with mock.patch.object(cast(Any, backend)._cache, "get_client", return_value=client):
            backend.record_recent_path("recent-key", "/p", 1000.0, 86400)  # no exception


class PageCacheRedisFailOpenTests(TestCase):
    def test_anonymous_page_cache_renders_normally_when_redis_is_unreachable(self) -> None:
        unreachable_caches = cache_configuration(
            default_redis_url="redis://127.0.0.1:1/0",
            environment="test",
        )
        with override_settings(
            CACHES=unreachable_caches,
            ANONYMOUS_PAGE_CACHE_ENABLED=True,
        ):
            self.assertIsNone(cache_generation())
            self.assertIsNone(cached_response("anon-page:v3:test:core.views.home:/:empty"))
            response = self.client.get("/")
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("X-Page-Cache", response)
            store_response(
                "anon-page:v3:test:core.views.home:/:empty",
                HttpResponse(response.content, status=response.status_code),
            )
