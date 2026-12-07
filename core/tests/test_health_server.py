"""Tests for the Gunicorn master-process dedicated health server."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

from django.test import SimpleTestCase

from core.health_server import DedicatedHealthServer


class _StubUpstreamHandler(BaseHTTPRequestHandler):
    status_code = 200
    body = b'{"status":"ready","source_sha":"abc123"}'
    calls = 0

    def do_GET(self) -> None:  # noqa: N802
        type(self).calls += 1
        self.send_response(type(self).status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(type(self).body)))
        self.end_headers()
        self.wfile.write(type(self).body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


class DedicatedHealthServerTests(SimpleTestCase):
    def _get(self, port: int, path: str) -> tuple[int, dict[str, object]]:
        url = f"http://127.0.0.1:{port}{path}"
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def test_startup_gates_on_upstream_then_decouples_from_worker_pool(self) -> None:
        _StubUpstreamHandler.status_code = 503
        _StubUpstreamHandler.body = b'{"status":"not_ready"}'
        _StubUpstreamHandler.calls = 0
        upstream = HTTPServer(("127.0.0.1", 0), _StubUpstreamHandler)
        upstream_port = upstream.server_address[1]
        upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        upstream_thread.start()
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)

        arbiter = SimpleNamespace(WORKERS={101: object()})
        health = DedicatedHealthServer(
            port=0,
            has_live_workers=lambda: bool(arbiter.WORKERS),
            upstream_ready_url=f"http://127.0.0.1:{upstream_port}/health/ready",
            upstream_timeout=1.0,
        )
        health.start()
        self.addCleanup(health.stop)

        # Before upstream returns 200, /health/ready stays 503.
        status, payload = self._get(health.port, "/health/ready")
        self.assertEqual(status, 503)
        self.assertEqual(payload["status"], "not_ready")

        # Once upstream returns 200, /health/ready caches the startup verdict.
        _StubUpstreamHandler.status_code = 200
        _StubUpstreamHandler.body = b'{"status":"ready","source_sha":"abc123"}'
        status, payload = self._get(health.port, "/health/ready")
        self.assertEqual(status, 200)
        self.assertEqual(payload["source_sha"], "abc123")
        calls_after_ready = _StubUpstreamHandler.calls

        # Even if upstream (worker pool) stalls or fails afterwards, /health/ready
        # stays 200 without hitting the worker pool again.
        _StubUpstreamHandler.status_code = 503
        status, payload = self._get(health.port, "/health/ready")
        self.assertEqual(status, 200)
        self.assertEqual(_StubUpstreamHandler.calls, calls_after_ready)

        # If all workers exit, /health/ready and /health/live return 503.
        arbiter.WORKERS.clear()
        status, _ = self._get(health.port, "/health/ready")
        self.assertEqual(status, 503)
        status, _ = self._get(health.port, "/health/live")
        self.assertEqual(status, 503)
