"""Tests for fail-open Redis cache backend and CACHES configuration."""

from __future__ import annotations

from typing import Any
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
