"""Per-request phase timing in the access log (intake bc7fe144)."""

from __future__ import annotations

import re
import time
from types import SimpleNamespace
from unittest.mock import patch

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
    _connection_steps,
    _sql_step,
    install_gthread_queue_timing,
    install_redis_timing,
)
from core.source_policy import GUNICORN_ACCESS_LOG_FORMAT

PHASE_FIELDS = (
    "spc_hit",
    "spc_miss",
    "spc_bytes",
    "view_ms",
    "pre_cpu_ms",
    "view_cpu_ms",
    "queue_ms",
    "inflight",
    "app_ms",
    "cpu_ms",
    "db_n",
    "db_ms",
    "dbp_n",
    "dbp_ms",
    "db_steps",
    "cache_n",
    "cache_ms",
    "gc_ms",
    "gc2_n",
    "render_ms",
    "ext_n",
    "ext_ms",
)


class RequestPhaseMiddlewareTests(TestCase):
    def test_step_trace_is_bounded_private_and_route_specific(self) -> None:
        def view(request):  # type: ignore[no-untyped-def]
            with connection.cursor() as cursor:
                for _ in range(25):
                    cursor.execute("SELECT %s AS private_identifier", ["private_value"])
            return HttpResponse("ok")

        for request in (
            RequestFactory().post("/onboarding/confirm/private_token/"),
            RequestFactory().get("/courses/example/module/homework"),
            RequestFactory().get("/accounts/google/login/callback/?code=private_code"),
            RequestFactory().post("/api/homework-drafts/3/questions/q-1"),
        ):
            RequestPhaseMiddleware(view)(request)
            steps = request.META["dtc.db_steps"].split(",")
            self.assertEqual(len(steps), 24)
            for step in steps:
                self.assertRegex(step, r"^p-select:[0-9]+$")
            self.assertEqual(request.META[DB_N_KEY], "25")
        other = RequestFactory().get("/")
        RequestPhaseMiddleware(view)(other)
        self.assertEqual(other.META["dtc.db_steps"], "-")

    def test_signup_write_has_a_distinct_label_from_identity_and_session(self) -> None:
        sql = (
            'WITH u_row AS (INSERT INTO "accounts_user" (email) VALUES (%s) RETURNING id), '
            's_row AS (INSERT INTO "socialaccount_socialaccount" SELECT id FROM u_row) '
            "SELECT id FROM u_row"
        )
        self.assertEqual(_sql_step(sql), "with-signup")
        for marker, label in (("locked_intent", "locked-intent"), ("lp_row", "profile")):
            confirmation = sql.replace("WITH ", f"WITH {marker} AS (SELECT 1), ")
            self.assertEqual(_sql_step(confirmation), f"with-{label}")
        self.assertEqual(_sql_step("SELECT * FROM accounts_loginidentity"), "select-identity")
        self.assertEqual(
            _sql_step("WITH retired AS (DELETE FROM django_session) SELECT 1"), "with-session"
        )

    def test_draft_cte_has_a_fixed_label_even_when_it_checks_enrollment(self) -> None:
        sql = (
            'WITH guarded AS (SELECT 1 FROM "courses_enrollment"), '
            'written AS (UPDATE "cb_homework_steps_homeworkdraft" SET answers = %s) '
            "SELECT * FROM written"
        )
        self.assertEqual(_sql_step(sql), "with-draft")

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


class SharedValueFieldTests(SimpleTestCase):
    """Intake 949f18e6: spc_hit / spc_miss / spc_bytes / view_ms."""

    def test_shared_reads_count_hits_misses_and_reply_bytes(self) -> None:
        conn = SimpleNamespace()
        read = request_phases._timed_redis(lambda self: [b"abcd", None, b"ef"], counts=True)
        other = request_phases._timed_redis(lambda self: b"x" * 100, counts=True)

        def view(request):  # type: ignore[no-untyped-def]
            other(conn)  # a page-cache read is not a shared value
            with request_phases.shared_read():
                read(conn)
            request_phases.note_shared_value(hit=True)
            request_phases.note_shared_value(hit=True)
            request_phases.note_shared_value(hit=False)
            return HttpResponse("ok")

        request = RequestFactory().get("/")
        RequestPhaseMiddleware(view)(request)
        self.assertEqual(request.META[request_phases.SPC_HIT_KEY], "2")
        self.assertEqual(request.META[request_phases.SPC_MISS_KEY], "1")
        self.assertEqual(request.META[request_phases.SPC_BYTES_KEY], "6")
        request_phases.note_shared_value(hit=True)  # outside a request: no error

    def test_cpu_split_uses_thread_clock_only_for_traced_views(self) -> None:
        timed = request_phases._timed_view(lambda request: HttpResponse("ok"))
        for request in (
            RequestFactory().post("/api/homework-drafts/3/questions/q-1"),
            RequestFactory().get("/accounts/google/login/callback/"),
        ):
            with patch.object(time, "thread_time", side_effect=[1.0, 1.025, 1.065, 1.080]):
                RequestPhaseMiddleware(timed)(request)
            self.assertEqual(request.META["dtc.pre_cpu_ms"], "25")
            self.assertEqual(request.META["dtc.view_cpu_ms"], "40")
            self.assertEqual(request.META[CPU_MS_KEY], "80")

        for request, handler in (
            (RequestFactory().get("/"), timed),
            (
                RequestFactory().post("/api/homework-drafts/3/questions/q-1"),
                lambda r: HttpResponse(status=403),
            ),
        ):
            with patch.object(time, "thread_time", side_effect=[1.0, 1.015]):
                RequestPhaseMiddleware(handler)(request)
            self.assertEqual(request.META["dtc.pre_cpu_ms"], "-")
            self.assertEqual(request.META["dtc.view_cpu_ms"], "-")

    def test_view_time_is_the_view_callables_own_time(self) -> None:
        request_phases.install_view_timing()
        request_phases.install_view_timing()
        from django.core.handlers.base import BaseHandler

        def slow_view(request):  # type: ignore[no-untyped-def]
            time.sleep(0.01)
            return HttpResponse("done")

        timed = BaseHandler().make_view_atomic(slow_view)

        def outer(request):  # type: ignore[no-untyped-def]
            self.assertEqual(timed(request).status_code, 200)
            return HttpResponse("ok")

        request = RequestFactory().get("/")
        RequestPhaseMiddleware(outer)(request)
        self.assertGreaterEqual(int(request.META[request_phases.VIEW_MS_KEY]), 9)


class RenderTimingTests(SimpleTestCase):
    def test_outermost_template_render_is_timed_once(self) -> None:
        from django.template import Context, Template

        inner = Template("{% for i in items %}{{ i }}{% endfor %}")

        class Slow:
            def __str__(self) -> str:
                time.sleep(0.01)
                # A nested render (as an include does) must not add twice.
                return inner.render(Context({"items": range(3)}))

        outer = Template("{{ slow }}{{ slow }}")
        outer.render(Context({"slow": Slow()}))  # outside a request: not measured

        def view(request):  # type: ignore[no-untyped-def]
            return HttpResponse(outer.render(Context({"slow": Slow()})))

        request = RequestFactory().get("/")
        started = time.perf_counter()
        RequestPhaseMiddleware(view)(request)
        app_ms = (time.perf_counter() - started) * 1000
        render_ms = int(request.META["dtc.render_ms"])
        self.assertGreaterEqual(render_ms, 20)
        self.assertLessEqual(render_ms, app_ms + 1)
        self.assertEqual(request.META["dtc.ext_n"], "0")
        self.assertEqual(request.META["dtc.ext_ms"], "0")

    def test_view_without_templates_logs_zero(self) -> None:
        request = RequestFactory().get("/")
        RequestPhaseMiddleware(lambda request: HttpResponse("ok"))(request)
        self.assertEqual(request.META["dtc.render_ms"], "0")


class OutsideCallTimingTests(SimpleTestCase):
    def test_stacked_client_layers_count_one_call(self) -> None:
        client = SimpleNamespace()
        low = request_phases._timed_outermost(lambda self: time.sleep(0.005), kind="ext")

        def high_impl(self):  # type: ignore[no-untyped-def]
            low(self)  # e.g. requests -> urllib3 -> http.client
            low(self)  # a retry inside the same logical call

        high = request_phases._timed_outermost(high_impl, kind="ext")
        high(client)  # outside a request: not measured, no error

        def view(request):  # type: ignore[no-untyped-def]
            high(client)
            low(client)
            return HttpResponse("ok")

        request = RequestFactory().get("/")
        RequestPhaseMiddleware(view)(request)
        self.assertEqual(request.META["dtc.ext_n"], "2")
        self.assertGreaterEqual(int(request.META["dtc.ext_ms"]), 14)

    def test_real_clients_are_wrapped_idempotently(self) -> None:
        import http.client
        import urllib.request

        from urllib3.connectionpool import HTTPConnectionPool

        request_phases.install_outside_call_timing()
        request_phases.install_outside_call_timing()
        for owner, name in (
            (http.client.HTTPConnection, "getresponse"),
            (urllib.request.OpenerDirector, "open"),
            (HTTPConnectionPool, "urlopen"),
        ):
            method = getattr(owner, name)
            self.assertTrue(getattr(method, "__dtc_request_phases__", False))
            self.assertFalse(getattr(method.__wrapped__, "__dtc_request_phases__", False))

    def test_local_http_call_is_counted_once(self) -> None:
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        import requests

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *args: object) -> None:
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/"

        def view(request):  # type: ignore[no-untyped-def]
            requests.get(url, timeout=5)
            return HttpResponse("ok")

        request = RequestFactory().get("/")
        RequestPhaseMiddleware(view)(request)
        self.assertEqual(request.META["dtc.ext_n"], "1")


class AccessFormatTests(SimpleTestCase):
    def test_explicit_commit_failure_records_time_and_restores_wrapper(self) -> None:
        def fail() -> None:
            raise RuntimeError("private_detail")

        conn = SimpleNamespace(alias="default", commit=fail)
        steps: list[str] = []
        with self.assertRaises(RuntimeError), _connection_steps(conn, steps, "commit"):
            conn.commit()
        self.assertIs(conn.commit, fail)
        self.assertRegex(",".join(steps), r"^p-commit:[0-9]+$")
        self.assertEqual(
            _sql_step('UPDATE "django_session" SET session_data = %s'), "update-session"
        )
        self.assertEqual(_sql_step("SELECT pg_current_wal_lsn()::text"), "select-wal")
        self.assertEqual(_sql_step("SELECT 1 FROM surveys_surveyresponse"), "select-survey")
        self.assertEqual(_sql_step("private_identifier"), "other")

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
