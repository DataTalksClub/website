"""Dedicated health HTTP server decoupled from the Gunicorn worker pool.

Docker's container healthcheck probes ``/health/ready`` every 2 s (60 retries).
When that probe shares the Gunicorn worker pool, a sustained traffic spike
(such as a newsletter send) can queue health probes past their 2 s timeout,
turning a live container Docker-unhealthy and causing Traefik to eject it with
503 "no available server" (2026-12-07 incident).

This module runs a tiny stdlib ``ThreadingHTTPServer`` inside the Gunicorn
master process on ``127.0.0.1:<HEALTH_SERVER_PORT>`` (default ``8001``):

* On startup it gates ``/health/ready`` on the real Django ``/health/ready``
  endpoint (config, database, migrations) returning HTTP 200 at least once.
* Once startup readiness has passed, ``/health/ready`` answers HTTP 200
  immediately as long as the Gunicorn master has at least one live worker —
  never blocking on the worker request queue.
* If all workers exit or the master process terminates, ``/health/ready``
  returns HTTP 503 or stops listening.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

DEFAULT_HEALTH_SERVER_HOST = "127.0.0.1"
DEFAULT_HEALTH_SERVER_PORT = 8001
DEFAULT_UPSTREAM_READY_URL = "http://127.0.0.1:8000/health/ready"
DEFAULT_UPSTREAM_TIMEOUT_SECONDS = 2.0

logger = logging.getLogger("gunicorn.error")


class _ReuseThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64


class ReadinessState:
    """Tracks one-time startup readiness and live worker presence."""

    def __init__(
        self,
        *,
        has_live_workers: Callable[[], bool],
        upstream_ready_url: str = DEFAULT_UPSTREAM_READY_URL,
        upstream_timeout: float = DEFAULT_UPSTREAM_TIMEOUT_SECONDS,
    ) -> None:
        self._has_live_workers = has_live_workers
        self._upstream_ready_url = upstream_ready_url
        self._upstream_timeout = upstream_timeout
        self._lock = threading.Lock()
        self._ready = False
        self._payload: bytes = b'{"status":"not_ready"}'

    def is_live(self) -> bool:
        try:
            return bool(self._has_live_workers())
        except Exception:
            return False

    def probe_startup_once(self) -> tuple[int, bytes]:
        """Probe Django's /health/ready until it returns 200 once."""
        if not self.is_live():
            return 503, b'{"status":"not_ready","reason":"no_live_workers"}'
        with self._lock:
            if self._ready:
                return 200, self._payload
        try:
            with urllib.request.urlopen(
                self._upstream_ready_url,
                timeout=self._upstream_timeout,
            ) as response:
                body = response.read()
                if response.status == 200:
                    with self._lock:
                        self._ready = True
                        self._payload = body or b'{"status":"ready"}'
                        return 200, self._payload
                return 503, body or b'{"status":"not_ready"}'
        except (urllib.error.URLError, OSError, ValueError):
            return 503, b'{"status":"not_ready","reason":"startup_probe_pending"}'

    def ready_response(self) -> tuple[int, bytes]:
        if not self.is_live():
            return 503, b'{"status":"not_ready","reason":"no_live_workers"}'
        with self._lock:
            if self._ready:
                return 200, self._payload
        return self.probe_startup_once()

    def live_response(self) -> tuple[int, bytes]:
        if not self.is_live():
            return 503, b'{"status":"not_live","reason":"no_live_workers"}'
        return 200, json.dumps({"status": "ok"}).encode("utf-8")


def _make_handler(state: ReadinessState) -> type[BaseHTTPRequestHandler]:
    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/health/ready":
                status, body = state.ready_response()
            elif path == "/health/live":
                status, body = state.live_response()
            else:
                status, body = 404, b'{"status":"not_found"}'
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "private, no-store, max-age=0")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return HealthHandler


class DedicatedHealthServer:
    """Lifecycle wrapper for the background health HTTP listener."""

    def __init__(
        self,
        *,
        host: str = DEFAULT_HEALTH_SERVER_HOST,
        port: int = DEFAULT_HEALTH_SERVER_PORT,
        has_live_workers: Callable[[], bool],
        upstream_ready_url: str = DEFAULT_UPSTREAM_READY_URL,
        upstream_timeout: float = DEFAULT_UPSTREAM_TIMEOUT_SECONDS,
    ) -> None:
        self.state = ReadinessState(
            has_live_workers=has_live_workers,
            upstream_ready_url=upstream_ready_url,
            upstream_timeout=upstream_timeout,
        )
        self._httpd = _ReuseThreadingHTTPServer((host, port), _make_handler(self.state))
        self.port: int = int(self._httpd.server_address[1])
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="gunicorn-health-server",
            daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def configured_health_server_port() -> int:
    raw = os.getenv("HEALTH_SERVER_PORT", str(DEFAULT_HEALTH_SERVER_PORT))
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_HEALTH_SERVER_PORT


def start_for_gunicorn(arbiter: Any) -> DedicatedHealthServer | None:
    """Start the dedicated health server from Gunicorn's ``when_ready`` hook."""
    port = configured_health_server_port()
    if port <= 0:
        return None
    try:
        server = DedicatedHealthServer(
            host=os.getenv("HEALTH_SERVER_HOST", DEFAULT_HEALTH_SERVER_HOST),
            port=port,
            has_live_workers=lambda: bool(getattr(arbiter, "WORKERS", None)),
            upstream_ready_url=os.getenv("HEALTH_UPSTREAM_READY_URL", DEFAULT_UPSTREAM_READY_URL),
        )
        server.start()
        return server
    except OSError as error:
        logger.warning(
            "gunicorn_health_server_start_failed port=%s exception_type=%s",
            port,
            type(error).__name__,
        )
        return None
