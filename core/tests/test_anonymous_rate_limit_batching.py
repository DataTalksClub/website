"""One Redis round trip for the anonymous leaderboard budgets (speed-neon).

``GET /courses/<course>/<cohort>/leaderboard/<enrollment_id>/`` is the
site's hottest route by total server time, and on a warm key every anonymous
hit paid four sequential Redis round trips for rate limiting alone: the
per-client counter's ``add``-then-``incr`` plus the route-wide entry
counter's ``add``-then-``incr`` (about 20 ms each on the production link).
``admit_request`` counts both budgets in one ``EVAL`` instead; these tests pin
that shape: one script call per request, unchanged fixed-window semantics
(a refused client still does not burn the shared entry budget), and fail-open
admission on a cache outage.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest import mock

from django.core.cache import caches
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from redis.exceptions import ConnectionError as RedisConnectionError

import core.anonymous_rate_limit as rate_limit
from core.anonymous_rate_limit import (
    _COUNT_MANY_SCRIPT,
    _COUNT_PAIR_SCRIPT,
    admit_request,
)
from core.page_cache import reset_page_cache_state


class FakeRedisClient:
    """Emulates the two Lua counters over a dict, counting ``eval`` calls."""

    def __init__(self) -> None:
        self.store: dict[str, int] = {}
        self.evals: list[tuple[str, int, tuple[Any, ...]]] = []

    def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> list[int]:
        self.evals.append((script, numkeys, keys_and_args))
        keys = [str(key) for key in keys_and_args[:numkeys]]
        argv = [int(arg) for arg in keys_and_args[numkeys:]]
        if script == _COUNT_MANY_SCRIPT:
            assert len(argv) == len(keys)
            return [self._incr(key) for key in keys]
        assert script == _COUNT_PAIR_SCRIPT
        assert numkeys == 2 and len(argv) == 3
        client_count = self._incr(keys[0])
        entry_count = 0
        if client_count <= argv[2]:
            entry_count = self._incr(keys[1])
        return [client_count, entry_count]

    def _incr(self, key: str) -> int:
        self.store[key] = self.store.get(key, 0) + 1
        return self.store[key]


@contextmanager
def stub_redis_client() -> Iterator[FakeRedisClient]:
    """Serve the rate limiter's Lua path from an in-memory fake (one ``eval``)."""

    backend = caches["default"]
    fake = FakeRedisClient()
    with mock.patch.object(
        rate_limit,
        "_raw_client_and_keys",
        lambda keys: (fake, [backend.make_and_validate_key(key) for key in keys]),
    ):
        yield fake


def _namespaced_suffix(raw_key: str) -> str:
    return str(caches["default"].make_and_validate_key(raw_key))


@override_settings(ANONYMOUS_LEADERBOARD_RATE=(30, 60), ANONYMOUS_LEADERBOARD_ENTRY_RATE=(2, 60))
class BatchedCountersTests(TestCase):
    def test_pair_moves_both_counters_in_one_eval(self) -> None:
        with stub_redis_client() as fake:
            self.assertIsNone(admit_request(identity="abc", count_entry=True, now=1000.0))
            self.assertIsNone(admit_request(identity="abc", count_entry=True, now=1001.0))
        self.assertEqual(len(fake.evals), 2)
        script, numkeys, args = fake.evals[0]
        self.assertEqual(script, _COUNT_PAIR_SCRIPT)
        self.assertEqual(numkeys, 2)
        # KEYS: the per-client and the route-wide bucket; ARGV: both TTLs
        # (window + 5, as ``add`` used) and the per-client limit.
        self.assertTrue(str(args[0]).endswith("anon-rate:leaderboard:abc:16"))
        self.assertTrue(str(args[1]).endswith("anon-rate:leaderboard-entry:route:16"))
        self.assertEqual(tuple(args[2:]), (65, 65, 30))
        client_key = _namespaced_suffix("anon-rate:leaderboard:abc:16")
        entry_key = _namespaced_suffix("anon-rate:leaderboard-entry:route:16")
        self.assertEqual(fake.store, {client_key: 2, entry_key: 2})

    def test_refused_client_does_not_burn_the_entry_budget(self) -> None:
        with (
            override_settings(ANONYMOUS_LEADERBOARD_RATE=(1, 60)),
            stub_redis_client() as fake,
        ):
            self.assertIsNone(admit_request(identity="x", count_entry=True, now=1000.0))
            retry = admit_request(identity="x", count_entry=True, now=1001.0)
        self.assertEqual(retry, 20)  # (17 * 60 - 1001) + 1, as ``_count`` computes.
        entry_key = _namespaced_suffix("anon-rate:leaderboard-entry:route:16")
        self.assertEqual(fake.store.get(entry_key), 1)

    def test_entry_budget_refuses_while_the_client_admits(self) -> None:
        with (
            override_settings(
                ANONYMOUS_LEADERBOARD_RATE=(1000, 60),
                ANONYMOUS_LEADERBOARD_ENTRY_RATE=(1, 60),
            ),
            stub_redis_client() as fake,
        ):
            self.assertIsNone(admit_request(identity="a", count_entry=True, now=1000.0))
            retry = admit_request(identity="b", count_entry=True, now=1001.0)
        self.assertEqual(retry, 20)
        self.assertEqual(len(fake.evals), 2)

    def test_empty_identity_counts_only_the_entry_budget(self) -> None:
        with stub_redis_client() as fake:
            self.assertIsNone(admit_request(identity="", count_entry=True, now=1000.0))
        self.assertEqual(len(fake.evals), 1)
        script, numkeys, _args = fake.evals[0]
        self.assertEqual((script, numkeys), (_COUNT_MANY_SCRIPT, 1))
        self.assertEqual(len(fake.store), 1)

    def test_client_only_path_counts_one_key(self) -> None:
        with stub_redis_client() as fake:
            self.assertIsNone(admit_request(identity="abc", count_entry=False, now=1000.0))
        self.assertEqual(len(fake.evals), 1)
        script, numkeys, _args = fake.evals[0]
        self.assertEqual((script, numkeys), (_COUNT_MANY_SCRIPT, 1))
        self.assertEqual(len(fake.store), 1)

    def test_redis_outage_admits(self) -> None:
        backend = caches["default"]
        failing = FakeRedisClient()

        def _raise(*args: Any, **kwargs: Any) -> Any:
            raise RedisConnectionError("down")

        failing.eval = _raise  # type: ignore[method-assign]
        with mock.patch.object(
            rate_limit,
            "_raw_client_and_keys",
            lambda keys: (failing, [backend.make_and_validate_key(key) for key in keys]),
        ):
            self.assertIsNone(admit_request(identity="abc", count_entry=True, now=1000.0))


@override_settings(ANONYMOUS_LEADERBOARD_RATE=(2, 60), ANONYMOUS_LEADERBOARD_ENTRY_RATE=(1, 60))
class LocMemFallbackTests(TestCase):
    """Without a Redis client the same budgets count through the public API."""

    def test_fallback_matches_the_batched_semantics(self) -> None:
        self.assertIs(rate_limit._raw_client_and_keys(["k"]), None)
        self.assertIsNone(admit_request(identity="a", count_entry=True, now=1000.0))
        # The second request spends the route-wide budget of 1 per minute.
        self.assertEqual(admit_request(identity="b", count_entry=True, now=1001.0), 20)
        # A third client is refused by the entry budget too, and the window
        # rolling over admits again.
        self.assertEqual(admit_request(identity="c", count_entry=True, now=1002.0), 19)
        self.assertIsNone(admit_request(identity="d", count_entry=True, now=1060.0))


@override_settings(
    ANONYMOUS_LEADERBOARD_RATE=(1000, 60),
    ANONYMOUS_LEADERBOARD_ENTRY_RATE=(1000, 60),
    ANONYMOUS_PAGE_CACHE_ENABLED=True,
)
class BreakdownSingleRoundTripTests(TestCase):
    """One anonymous breakdown render costs one rate-limit round trip."""

    def setUp(self) -> None:
        super().setUp()
        from django.contrib.auth import get_user_model

        from courses.models import Course, Enrollment
        from test_support.course_catalog import make_cohort

        reset_page_cache_state()
        self.addCleanup(reset_page_cache_state)
        caches["default"].clear()
        self.addCleanup(caches["default"].clear)
        self.family = Course.objects.create(slug="batch-family", title="Batch Zoomcamp")
        self.cohort = make_cohort(self.family, 2026)
        learner = get_user_model().objects.create_user(username="batch-learner")
        self.enrollment = Enrollment.objects.create(
            student=learner, course=self.cohort, display_name="Quiet Otter", total_score=42
        )
        self.breakdown = reverse(
            "cohort_leaderboard_score_breakdown",
            kwargs={
                "course_slug": self.family.slug,
                "cohort_identifier": self.cohort.identifier,
                "enrollment_id": self.enrollment.id,
            },
        )
        # Warm the process-local announcement/navigation copies so the render
        # itself holds no other shared reads.
        self.client.get("/sponsors", HTTP_X_FORWARDED_FOR="203.0.113.7, 198.51.100.20")

    def test_breakdown_costs_one_eval_and_two_statements(self) -> None:
        # Typed as Any so mypy accepts it as **extra on Client.get.
        viewer: dict[str, Any] = {"HTTP_X_FORWARDED_FOR": "203.0.113.7, 198.51.100.20"}
        with stub_redis_client() as fake:
            with CaptureQueriesContext(connection) as cold:
                first = self.client.get(self.breakdown, **viewer)
            with CaptureQueriesContext(connection) as warm:
                second = self.client.get(self.breakdown, **viewer)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        # Both budgets move in one Lua script per request (was four cache
        # calls: add + incr for each budget).
        self.assertEqual(len(fake.evals), 2)
        for script, _numkeys, _args in fake.evals:
            self.assertEqual(script, _COUNT_PAIR_SCRIPT)
        # The cold render is the enrollment plus one combined homework and
        # project submissions read, all by indexed id lookups; nothing else reads.
        self.assertEqual(len(cold), 2, [q["sql"][:120] for q in cold])
        self.assertEqual(len(warm), 2)
