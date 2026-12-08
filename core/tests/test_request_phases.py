"""Per-request phase timing in the access log (intake bc7fe144)."""

from __future__ import annotations

import re
import time
from types import SimpleNamespace

from django.db import connection
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase

from core import request_phases
from core.request_phases import (
    APP_MS_KEY,
    CACHE_MS_KEY,
    CACHE_N_KEY,
    CPU_MS_KEY,
    DB_MS_KEY,
    DB_N_KEY,
    DBP_N_KEY,
    INFLIGHT_KEY,
    QUEUE_MS_KEY,
    RequestPhaseMiddleware,
    install_gthread_queue_timing,
    install_redis_timing,
)
from core.source_policy import GUNICORN_ACCESS_LOG_FORMAT

PHASE_FIELDS = (
    "queue_ms",
    "inflight",
    "app_ms",
    "cpu_ms",
    "db_n",
    "db_ms",
    "dbp_n",
    "dbp_ms",
    "cache_n",
    "cache_ms",
    "gc_ms",
    "gc2_n",
)


class RequestPhaseMiddlewareTests(TestCase):
    def test_counts_sql_and_cpu(self) -> None:
        def view(request):  # type: ignore[no-untyped-def]
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
                cursor.execute("SELECT 2")
            sum(i * i for i in range(20000))
            return HttpResponse("ok")

        request = RequestFactory().get("/")
        RequestPhaseMiddleware(view)(request)
        meta = request.META
        self.assertEqual(meta[DB_N_KEY], "2")
        self.assertEqual(meta[DBP_N_KEY], "2")
        self.assertEqual(meta[INFLIGHT_KEY], "0")
        self.assertEqual(meta[QUEUE_MS_KEY], "-")
        self.assertGreaterEqual(int(meta[APP_MS_KEY]), int(meta[DB_MS_KEY]))
        self.assertGreaterEqual(int(meta[CPU_MS_KEY]), 0)
        self.assertEqual(meta[CACHE_N_KEY], "0")

    def test_full_stack_request_is_labelled(self) -> None:
        response = self.client.get("/sponsors")
        meta = response.wsgi_request.META
        for key in (APP_MS_KEY, CPU_MS_KEY, DB_N_KEY, DB_MS_KEY, CACHE_N_KEY, CACHE_MS_KEY):
            self.assertRegex(meta[key], r"^\d+$")

    def test_queue_wait_from_gthread_hooks_is_consumed_once(self) -> None:
        handled: list[str] = []

        def view(request):  # type: ignore[no-untyped-def]
            return HttpResponse("ok")

        worker = SimpleNamespace(enqueue_req=lambda conn: None, handle=None)

        def handle(conn):  # type: ignore[no-untyped-def]
            request = RequestFactory().get("/")
            RequestPhaseMiddleware(view)(request)
            handled.append(request.META[QUEUE_MS_KEY])
            return (False, conn)

        worker.handle = handle
        self.assertTrue(install_gthread_queue_timing(worker))
        self.assertFalse(install_gthread_queue_timing(worker))
        conn = SimpleNamespace()
        worker.enqueue_req(conn)
        conn._dtc_queued_at -= 0.05  # the connection waited 50 ms for a thread
        worker.handle(conn)
        self.assertGreaterEqual(int(handled[0]), 50)
        request = RequestFactory().get("/")
        RequestPhaseMiddleware(view)(request)
        self.assertEqual(request.META[QUEUE_MS_KEY], "-")


class GcTimingTests(SimpleTestCase):
    def test_full_collection_during_request_is_logged(self) -> None:
        import gc

        def view(request):  # type: ignore[no-untyped-def]
            gc.collect()
            return HttpResponse("ok")

        request = RequestFactory().get("/")
        RequestPhaseMiddleware(view)(request)
        self.assertEqual(request.META["dtc.gc2_n"], "1")
        self.assertRegex(request.META["dtc.gc_ms"], r"^\d+$")
        self.assertEqual(gc.callbacks.count(request_phases._gc_callback), 1)
        RequestPhaseMiddleware(view)
        self.assertEqual(gc.callbacks.count(request_phases._gc_callback), 1)


class RedisTimingTests(SimpleTestCase):
    def test_install_is_idempotent(self) -> None:
        from redis.connection import AbstractConnection

        self.assertTrue(install_redis_timing())
        self.assertTrue(install_redis_timing())
        inner = AbstractConnection.read_response.__wrapped__  # type: ignore[attr-defined]
        self.assertFalse(getattr(inner, "__dtc_request_phases__", False))

    def test_round_trips_are_counted_only_inside_a_request(self) -> None:
        conn = SimpleNamespace()
        read = request_phases._timed_redis(lambda self: time.sleep(0.002), counts=True)
        send = request_phases._timed_redis(lambda self: None, counts=False)
        read(conn)  # outside a request: not measured, no error

        def view(request):  # type: ignore[no-untyped-def]
            for _ in range(3):
                send(conn)
                read(conn)
            return HttpResponse("ok")

        request = RequestFactory().get("/")
        RequestPhaseMiddleware(view)(request)
        self.assertEqual(request.META[CACHE_N_KEY], "3")
        self.assertGreaterEqual(int(request.META[CACHE_MS_KEY]), 5)


class AccessFormatTests(SimpleTestCase):
    def test_format_carries_every_phase_field(self) -> None:
        for field in PHASE_FIELDS:
            self.assertRegex(
                GUNICORN_ACCESS_LOG_FORMAT,
                re.escape(f" {field}=%({{dtc.{field}}}e)s"),
            )

    def test_entrypoint_format_matches_source_policy(self) -> None:
        from pathlib import Path

        text = (Path(__file__).resolve().parents[2] / "entrypoint.sh").read_text()
        match = re.search(r"GUNICORN_ACCESS_LOG_FORMAT='([^']*)'", text)
        assert match is not None
        self.assertEqual(match.group(1), GUNICORN_ACCESS_LOG_FORMAT)
