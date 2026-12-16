"""Browser regressions for the QnA push transport.

Two layers, both against the real static scripts:

- Deterministic client-contract tests over a mocked socket/HTTP peer with a
  frozen clock: pushes drive reads; no timer schedules a question fetch,
  healthy or disconnected; reconnects never stop; every resubscription
  resyncs once, on the socket, and says so on the status line.
- One end-to-end journey with two real browsers, the real Django views, the
  real ASGI relay under uvicorn and a real Redis wire-protocol server: a
  participant submits from the room and the presenter sees the question
  without a manual refresh, with no periodic HTTP question fetches while the
  socket is healthy or down, and a question asked while the relay was down
  arrives on reconnect without any polling.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import secrets
import socket as socket_module
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import IO
from urllib.parse import urlparse

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.test import Client
from django.utils import timezone
from playwright.sync_api import Browser, Page, Route, WebSocketRoute, expect

from accounts.studio_test_support import make_studio_user
from event_qna import services
from event_qna.models import EventQnaSession
from events.identity import create_event_identity
from test_support.event_pictures import TEST_EVENT_DESCRIPTION, TEST_EVENT_PICTURE

pytestmark = pytest.mark.full

STATIC = Path(__file__).resolve().parents[1] / "event_qna/static/events/qna"
ORIGIN = "https://127.0.0.1:9443"
SOCKET_PATH = "/ws/qna/" + "a" * 64 + "/"
PRESENTER = """
<p id="qna-connection" hidden></p>
<p id="qna-banner"></p><h2 id="qna-present-heading"></h2>
<p id="qna-empty"></p><ol id="qna-list"></ol>
<template id="qna-present-question">
  <span class="qna-present-count"></span>
  <p class="qna-question-text"></p><p class="qna-meta"></p>
  <p class="qna-item-note"></p>
  <button name="pin"></button>
  <button name="answered"></button>
</template>
"""


def _present(
    page: Page,
    path: str | None,
    *,
    script_name: str = "present.js",
    presenter_key: str | None = None,
) -> tuple[list[str], list[WebSocketRoute]]:
    reads: list[str] = []
    sockets: list[WebSocketRoute] = []
    config = {"api_base": "/api/", "ws_path": path}
    if presenter_key:
        config["presenter_key"] = presenter_key
    html = (
        PRESENTER + f'<script id="qna-config" type="application/json">{json.dumps(config)}</script>'
    )

    def snapshot(route: Route) -> None:
        reads.append(route.request.url)
        route.fulfill(
            json={
                "state": "open",
                "items": [{"question_id": "one", "text": f"Snapshot {len(reads)}", "score": 1}],
                "etag": f'"version-{len(reads)}"',
            }
        )

    page.clock.install()
    page.route(ORIGIN + "/", lambda route: route.fulfill(content_type="text/html", body=html))
    page.route(ORIGIN + "/api/questions/**", snapshot)
    page.route_web_socket("**/*", lambda socket: sockets.append(socket))
    page.goto(ORIGIN + "/")
    for script in ("qna.js", script_name):
        page.add_script_tag(path=STATIC / script)
    expect(page.locator(".qna-question-text")).to_have_text("Snapshot 1")
    return reads, sockets


def test_present_updates_on_notifications_and_recovers_after_disconnect(browser: Browser) -> None:
    with browser.new_page() as page:
        reads, sockets = _present(page, SOCKET_PATH)
        assert len(sockets) == 1
        assert sockets[0].url == ORIGIN.replace("https:", "wss:") + SOCKET_PATH
        question = page.locator(".qna-question-text")
        connection = page.locator("#qna-connection")
        # The subscription resyncs once and rides the held ETag along.
        sockets[0].send('{"type":"ready"}')
        expect(question).to_have_text("Snapshot 2")
        assert "known_etag=" in reads[-1]
        # Healthy means silent on HTTP: two minutes without a socket push
        # produce no question read (the retired client re-read every minute).
        page.clock.run_for(130_000)
        assert len(reads) == 2
        # Stop virtual time so the trailing reconcile cannot race the push:
        # the push itself starts its read immediately.
        page.clock.pause_at(datetime.fromtimestamp(page.evaluate("Date.now()") / 1000 + 1, UTC))
        sockets[0].send('{"type":"changed"}')
        expect(question).to_have_text("Snapshot 3")
        assert len(reads) == 3
        page.clock.resume()
        page.clock.run_for(8_000)
        # One trailing replica-replay reconciliation per change, then silence.
        expect(question).to_have_text("Snapshot 4")
        assert len(reads) == 4
        page.clock.run_for(120_000)
        assert len(reads) == 4
        # A drop resyncs once and reports on the status line, then the retry
        # loop keeps going: the first new socket never subscribes and its
        # handshake times out, and the next one is already dialing.
        sockets[0].close()
        expect(question).to_have_text("Snapshot 5")
        page.clock.run_for(14_000)
        assert len(sockets) == 2
        expect(connection).to_have_text("The connection to the Q&A was lost. Retrying…")
        page.clock.run_for(5_000)
        assert len(sockets) == 3
        sockets[-1].send('{"type":"ready"}')
        expect(question).to_have_text("Snapshot 6")
        expect(connection).to_have_text("Connection restored.")
        page.clock.run_for(130_000)
        assert len(reads) == 6


@pytest.mark.parametrize("path", [None, "//other.invalid/ws/qna/", "https://other.invalid/socket"])
def test_without_a_trusted_socket_path_no_transport_refreshes_questions(
    browser: Browser, path: str | None
) -> None:
    with browser.new_page() as page:
        reads, sockets = _present(page, path)
        assert not sockets
        # The push transport cannot exist. The initial hydration stands; no
        # HTTP fallback schedule ever revives it.
        page.clock.run_for(130_000)
        assert len(reads) == 1
        expect(page.locator(".qna-question-text")).to_have_text("Snapshot 1")


def test_disconnected_room_never_polls_and_reconnects_past_five_attempts(
    browser: Browser,
) -> None:
    with browser.new_page() as page:
        reads, sockets = _present(page, SOCKET_PATH)
        assert len(reads) == 1
        # The transport is down from birth: every socket the client opens is
        # closed before it can subscribe. While it stays down no HTTP read is
        # scheduled at all, and the retry loop keeps going well past the old
        # five-attempt cap — backoffs of 2, 4, 8, 16, 32, 64, then the 30
        # second cap. Each window below fires exactly one redial.
        for window in (3_500, 5_000, 9_000, 17_000, 33_000, 65_000, 31_000):
            sockets[-1].close()
            page.evaluate("() => new Promise(resolve => setTimeout(resolve, 0))")
            page.clock.run_for(window)
        assert len(sockets) == 8
        assert len(reads) == 1
        expect(page.locator("#qna-connection")).to_have_text(
            "The connection to the Q&A was lost. Retrying…"
        )
        # A late subscription still flips the page back to live with one resync.
        sockets[-1].send('{"type":"ready"}')
        expect(page.locator(".qna-question-text")).to_have_text("Snapshot 2")
        expect(page.locator("#qna-connection")).to_have_text("Connection restored.")


def test_hidden_presenter_catches_up_on_return_without_per_change_reads(browser: Browser) -> None:
    with browser.new_page() as page:
        reads, sockets = _present(page, SOCKET_PATH)
        sockets[0].send('{"type":"ready"}')
        question = page.locator(".qna-question-text")
        expect(question).to_have_text("Snapshot 2")
        page.evaluate(
            "Object.defineProperty(document, 'hidden', {value: true, configurable: true})"
        )
        sockets[0].send('{"type":"changed"}')
        page.clock.run_for(1000)
        assert len(reads) == 2
        page.evaluate(
            "delete document.hidden; document.dispatchEvent(new Event('visibilitychange'))"
        )
        expect(question).to_have_text("Snapshot 3")


def test_audience_burst_reconciles_once_after_a_stale_conditional_read(browser: Browser) -> None:
    with browser.new_page() as page:
        reads, sockets = _present(page, SOCKET_PATH, script_name="room.js")
        sockets[0].send('{"type":"ready"}')
        question = page.locator(".qna-question-text")
        expect(question).to_have_text("Snapshot 2")
        page.clock.pause_at(datetime.fromtimestamp(page.evaluate("Date.now()") / 1000 + 1, UTC))
        requests: list[str] = []
        page.on("request", lambda request: requests.append(request.url))
        page.route(ORIGIN + "/api/questions/**", lambda route: route.fulfill(status=304), times=1)
        with page.expect_response(lambda response: response.status == 304):
            sockets[0].send('{"type":"changed"}')
            sockets[0].send('{"type":"changed"}')
            page.clock.run_for(99)
            assert requests == []
            page.clock.run_for(401)
        expect(question).to_have_text("Snapshot 2")
        page.clock.run_for(7100)
        expect(question).to_have_text("Snapshot 3")
        page.clock.run_for(30_000)
        assert len(reads) == 3


def test_present_coalesces_changes_during_a_read_without_losing_the_last_one(
    browser: Browser,
) -> None:
    with browser.new_page() as page:
        reads, sockets = _present(page, SOCKET_PATH)
        socket = sockets[0]
        socket.send('{"type":"ready"}')
        question = page.locator(".qna-question-text")
        expect(question).to_have_text("Snapshot 2")
        page.clock.pause_at(datetime.fromtimestamp(page.evaluate("Date.now()") / 1000 + 1, UTC))
        pending: list[Route] = []
        page.route(ORIGIN + "/api/questions/**", lambda route: pending.append(route), times=1)
        with page.expect_request("**/api/questions/**"):
            socket.send('{"type":"changed"}')
        for _ in range(5):
            socket.send('{"type":"changed"}')
        # Flush messages without advancing timers. The first request is still in flight.
        page.evaluate("document.readyState")
        assert len(reads) == 2
        pending[0].fulfill(status=304)
        expect(question).to_have_text("Snapshot 3")
        assert len(reads) == 3
        page.clock.run_for(7100)
        expect(question).to_have_text("Snapshot 4")
        assert len(reads) == 4


def _changed(key: str, revision: int = 3) -> str:
    payload = {
        "question_id": "two",
        "text": "<img src=x> Preview",
        "status": "visible",
        "score": 1,
        "author_name": None,
        "pinned": False,
        "created_at": "2026-12-15T21:40:00Z",
        "revision": revision,
    }
    iv = secrets.token_bytes(12)
    cipher = AESGCM(bytes.fromhex(key)).encrypt(iv, json.dumps(payload).encode(), None)
    return json.dumps({"type": "changed", "preview": base64.b64encode(iv + cipher).decode()})


def test_encrypted_presenter_preview_reconciles_without_resurrecting_deletions(
    browser: Browser,
) -> None:
    key = "12" * 32
    with browser.new_page() as page:
        _, sockets = _present(page, SOCKET_PATH, presenter_key=key)
        socket = sockets[0]
        socket.send('{"type":"ready"}')
        rows = page.locator(".qna-question-text")
        expect(rows).to_have_text("Snapshot 2")
        pending: list[Route] = []
        page.route(ORIGIN + "/api/questions/**", lambda route: pending.append(route))
        message = _changed(key)
        with page.expect_request("**/api/questions/**"):
            socket.send(message)
        expect(rows).to_have_text(["Snapshot 2", "<img src=x> Preview"])
        expect(page.locator("img")).to_have_count(0)
        pending.pop().fulfill(json={"revision": 2, "items": []})
        with page.expect_request("**/api/questions/**"):
            page.clock.fast_forward(7100)
        expect(rows).to_have_count(2)
        pending.pop().fulfill(json={"revision": 4, "items": []})
        expect(rows).to_have_count(0)
        for changed in [message, _changed("34" * 32, 5), '{"type":"changed"}']:
            page.route(
                ORIGIN + "/api/questions/**", lambda route: route.fulfill(status=304), times=1
            )
            with page.expect_response(lambda response: response.status == 304):
                socket.send(changed)
            expect(rows).to_have_count(0)


def _defer_decryption(page: Page) -> None:
    page.evaluate("""() => {
        const decrypt = crypto.subtle.decrypt.bind(crypto.subtle);
        crypto.subtle.decrypt = async (...args) => {
            const data = await decrypt(...args);
            await new Promise(resolve => window.resumeDecrypt = resolve);
            return data;
        };
    }""")


def test_moderation_cancels_pending_presenter_preview(browser: Browser) -> None:
    key = "12" * 32
    with browser.new_page() as page:
        _, sockets = _present(page, SOCKET_PATH, presenter_key=key)
        socket = sockets[0]
        socket.send('{"type":"ready"}')
        rows = page.locator(".qna-question-text")
        expect(rows).to_have_text("Snapshot 2")
        _defer_decryption(page)
        pending: list[Route] = []
        page.route(ORIGIN + "/api/questions/**", lambda route: pending.append(route))
        socket.send(_changed(key))
        page.wait_for_function("!!window.resumeDecrypt")
        socket.send('{"type":"changed"}')
        with page.expect_request("**/api/questions/**"):
            pending.pop().fulfill(json={"items": [{"question_id": "two", "text": "Stale"}]})
        page.evaluate("window.resumeDecrypt()")
        expect(rows).to_have_text("Snapshot 2")
        pending.pop().fulfill(json={"items": [], "revision": 4})
        expect(rows).to_have_count(0)


def test_stale_304_during_decryption_keeps_preview_until_expiry(browser: Browser) -> None:
    key = "12" * 32
    with browser.new_page() as page:
        _, sockets = _present(page, SOCKET_PATH, presenter_key=key)
        socket = sockets[0]
        socket.send('{"type":"ready"}')
        rows = page.locator(".qna-question-text")
        expect(rows).to_have_text("Snapshot 2")
        _defer_decryption(page)
        page.route(ORIGIN + "/api/questions/**", lambda route: route.fulfill(status=304))
        with page.expect_response(lambda response: response.status == 304):
            socket.send(_changed(key))
        page.wait_for_function("!!window.resumeDecrypt")
        page.evaluate("window.resumeDecrypt()")
        expect(rows).to_have_count(2)
        page.clock.fast_forward(11000)
        expect(rows).to_have_text("Snapshot 2")


class _RedisWire:
    """A real Redis wire-protocol (RESP2) server speaking the commands the
    QnA stack actually issues: pub/sub subscription frames for the relay's
    redis-py client, PUBLISH and the Lua committed-test publish for fanout,
    and the few string commands around them. The point is the real client
    library over a real socket — the relay hears genuine Redis frames.
    """

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.port = 0
        self._server: asyncio.AbstractServer | None = None
        self._clients: set[asyncio.StreamWriter] = set()
        self.channels: dict[bytes, set[asyncio.StreamWriter]] = {}
        self._store: dict[bytes, bytes] = {}
        self._thread.start()
        if not self._ready.wait(10):
            raise RuntimeError("the Redis wire server never started")

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._start())
        self._loop.run_forever()

    async def _start(self) -> None:
        self._server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        self._ready.set()

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        subs: list[bytes] = []
        self._clients.add(writer)
        try:
            while True:
                header = await reader.readuntil(b"\r\n")
                if not header.startswith(b"*"):
                    raise ConnectionError("inline commands are not spoken here")
                count = int(header[1:])
                args: list[bytes] = []
                for _ in range(count):
                    spec = await reader.readuntil(b"\r\n")
                    if not spec.startswith(b"$"):
                        raise ConnectionError("bad bulk header")
                    length = int(spec[1:])
                    args.append((await reader.readexactly(length + 2))[:-2])
                reply = self._command(writer, args, subs)
                if reply:
                    writer.write(reply)
                    await writer.drain()
        except (
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
            ConnectionError,
            ConnectionResetError,
        ):
            pass
        finally:
            self._clients.discard(writer)
            for channel in subs:
                writers = self.channels.get(channel)
                if writers:
                    writers.discard(writer)
                    if not writers:
                        self.channels.pop(channel, None)
            writer.close()

    def _command(self, writer: asyncio.StreamWriter, args: list[bytes], subs: list[bytes]) -> bytes:
        name = args[0].decode("ascii", "replace").upper()
        if name == "PING":
            return b"+PONG\r\n"
        if name in {"CLIENT", "AUTH", "SELECT"}:
            return b"+OK\r\n"
        if name == "SUBSCRIBE":
            out = bytearray()
            for channel in args[1:]:
                self.channels.setdefault(channel, set()).add(writer)
                subs.append(channel)
                out += _redis_array(
                    _redis_bulk(b"subscribe"),
                    _redis_bulk(channel),
                    _redis_bulk(str(len(self.channels[channel])).encode()),
                )
            return bytes(out)
        if name == "UNSUBSCRIBE":
            out = bytearray()
            for channel in args[1:] or list(subs):
                if channel in self.channels:
                    self.channels[channel].discard(writer)
                    if not self.channels[channel]:
                        self.channels.pop(channel, None)
                subs[:] = [c for c in subs if c != channel]
                out += _redis_array(
                    _redis_bulk(b"unsubscribe"),
                    _redis_bulk(channel),
                    _redis_bulk(str(len(self.channels.get(channel, ()))).encode()),
                )
            return bytes(out)
        if name == "PUBLISH":
            return _redis_int(self._fanout(args[1], args[2]))
        if name == "EVAL":
            # publish_committed_preview: PUBLISH ARGV[-2] ARGV[-1].
            return _redis_int(self._fanout(args[-2], args[-1]))
        if name == "GET":
            return _redis_bulk(self._store.get(args[1]))
        if name == "SET":
            self._store[args[1]] = args[2]
            return b"+OK\r\n"
        if name == "DEL":
            removed = 0
            for key in args[1:]:
                if self._store.pop(key, None) is not None:
                    removed += 1
            return _redis_int(removed)
        if name == "EXISTS":
            return _redis_int(sum(1 for key in args[1:] if key in self._store))
        if name == "EXPIRE":
            return _redis_int(1 if args[1] in self._store else 0)
        if name == "TTL":
            return _redis_int(-1 if args[1] in self._store else -2)
        return b"-ERR unknown command\r\n"

    def _fanout(self, channel: bytes, payload: bytes) -> int:
        writers = list(self.channels.get(channel, ()))
        for writer in writers:
            try:
                writer.write(
                    _redis_array(
                        _redis_bulk(b"message"), _redis_bulk(channel), _redis_bulk(payload)
                    )
                )
            except Exception:
                self._clients.discard(writer)
        return len(writers)

    def close(self) -> None:
        self._loop.call_soon_threadsafe(self._stop)
        self._thread.join(timeout=5)

    def _stop(self) -> None:
        if self._server:
            self._server.close()
        for writer in list(self._clients):
            writer.close()
        # Let pending reader tasks observe the closed sockets before the loop
        # stops, or asyncio logs destroyed-pending-task noise at teardown.
        self._loop.call_later(0.1, self._loop.stop)


def _reserve_port() -> int:
    with socket_module.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def live_stack(live_server, settings):
    """One journey stack: a wire-level Redis, the relay subprocess and a
    same-origin proxy in front of the Django live server, with the QnA push
    settings on for the duration of the test.
    """
    redis = _RedisWire()
    relay_port = _reserve_port()
    proxy = _OriginProxy(urlparse(live_server.url).port, relay_port)
    origin = f"http://127.0.0.1:{proxy.port}"
    settings.QNA_WEBSOCKETS_ENABLED = True
    settings.QNA_REDIS_URL = f"redis://127.0.0.1:{redis.port}/0"
    relay = _Relay(
        f"redis://127.0.0.1:{redis.port}/0",
        origin,
        relay_port,
        Path(".tmp/qna-live-e2e"),
    )
    relay.start()
    try:
        yield SimpleNamespace(redis=redis, relay=relay, proxy=proxy, url=origin)
    finally:
        relay.stop()
        proxy.close()
        redis.close()


def _track_questions(page: Page, reads: list[str]) -> None:
    def _on_request(event) -> None:
        if "/qna/api/questions" in event.url:
            reads.append(event.url)

    page.on("request", _on_request)


@pytest.mark.django_db(transaction=True)
def test_two_browsers_push_a_new_question_to_the_presenter_over_the_real_relay(
    browser: Browser, live_stack
) -> None:
    event = create_event_identity(
        picture=TEST_EVENT_PICTURE,
        description=TEST_EVENT_DESCRIPTION,
        speakers=[("synthetic-speaker", "Synthetic Speaker")],
        title="Synthetic QnA live socket webinar",
        starts_at=timezone.now() + timedelta(days=1),
        source_repository="synthetic/qna-live-updates",
        source_revision="r1",
        source_key="qna-live-updates",
        event_type="webinar",
        status="upcoming",
    )
    services.transition_session(event.content_id, EventQnaSession.State.OPEN)
    qna_path = services.event_qna_path(event)
    presenter_user = make_studio_user(username="qna-e2e-presenter", roles=("site_admin",))
    client = Client()
    client.force_login(presenter_user)
    presenter_context = browser.new_context()
    participant_context = browser.new_context()
    presenter_reads: list[str] = []
    participant_reads: list[str] = []
    try:
        presenter_page = presenter_context.new_page()
        presenter_context.add_cookies(
            [
                {
                    "name": settings.SESSION_COOKIE_NAME,
                    "value": client.cookies[settings.SESSION_COOKIE_NAME].value,
                    "url": live_stack.url,
                }
            ]
        )
        _track_questions(presenter_page, presenter_reads)
        presenter_page.goto(f"{live_stack.url}{qna_path}/present/")
        expect(presenter_page.locator("#qna-connection")).to_be_hidden()
        participant_page = participant_context.new_page()
        _track_questions(participant_page, participant_reads)
        participant_page.goto(f"{live_stack.url}{qna_path}/")
        expect(participant_page.locator("#qna-connection")).to_be_hidden()
        # A settled, healthy room is silent on HTTP: twelve idle seconds
        # produce no question read on either page (the retired client re-read
        # every minute when healthy and every few seconds when disconnected).
        time.sleep(3)
        presenter_reads.clear()
        participant_reads.clear()
        time.sleep(12)
        assert presenter_reads == []
        assert participant_reads == []
        # A participant submits; the presenter renders it with no manual
        # refresh: socket push, then the confirming read.
        text = "Will the presenter see this without a manual refresh?"
        participant_page.locator("#qna-text").fill(text)
        participant_page.get_by_role("button", name="Send").click()
        expect(presenter_page.get_by_text(text).first).to_be_visible(timeout=10_000)
        expect(participant_page.get_by_text(text).first).to_be_visible(timeout=10_000)
        # The trailing reconcile lands; then the room is silent again.
        time.sleep(9)
        presenter_reads.clear()
        participant_reads.clear()
        time.sleep(12)
        assert presenter_reads == []
        assert participant_reads == []
        # Kill the relay: the status line flips and the pages stay silent on
        # HTTP while it is down — no fallback polling of any interval.
        live_stack.relay.stop()
        expect(participant_page.locator("#qna-connection")).to_have_text(
            "The connection to the Q&A was lost. Retrying…", timeout=15_000
        )
        presenter_reads.clear()
        participant_reads.clear()
        time.sleep(12)
        assert presenter_reads == []
        assert participant_reads == []
        # A question asked while the relay is down still reaches the presenter
        # on reconnect: the backoff redials, the ready resync fetches the
        # missed item, and the status line says restored — no manual refresh.
        second = "Asked while the relay was down; arrives via the reconnect resync."
        participant_page.locator("#qna-text").fill(second)
        participant_page.get_by_role("button", name="Send").click()
        live_stack.relay.start()
        expect(participant_page.locator("#qna-connection")).to_have_text(
            "Connection restored.", timeout=30_000
        )
        # Each page redials on its own backoff ladder (up to the 31s cap
        # before its next attempt), so allow a full ladder here.
        expect(presenter_page.locator("#qna-connection")).to_have_text(
            "Connection restored.", timeout=45_000
        )
        expect(presenter_page.get_by_text(second).first).to_be_visible(timeout=10_000)
    finally:
        presenter_context.close()
        participant_context.close()


def _redis_bulk(value: bytes | None) -> bytes:
    if value is None:
        return b"$-1\r\n"
    return b"$" + str(len(value)).encode() + b"\r\n" + value + b"\r\n"


def _redis_array(*parts: bytes) -> bytes:
    return b"*" + str(len(parts)).encode() + b"\r\n" + b"".join(parts)


def _redis_int(value: int) -> bytes:
    return b":" + str(value).encode() + b"\r\n"


_REPO_ROOT = Path(__file__).resolve().parents[1]


class _Relay:
    """The real relay application under uvicorn as a subprocess — the same
    process shape production runs — pointed at the wire-level Redis and the
    page origin, ready when /health/ready says so.
    """

    def __init__(self, redis_url: str, origin: str, port: int, log_dir: Path) -> None:
        self._redis_url = redis_url
        self._origin = origin
        self._port = port
        self._log_dir = log_dir
        self._proc: subprocess.Popen[bytes] | None = None
        self._log: IO[str] | None = None

    @property
    def port(self) -> int:
        return self._port

    def start(self) -> None:
        if self._proc is not None:
            return
        self._log_dir.mkdir(parents=True, exist_ok=True)
        log = (self._log_dir / "relay.log").open("a", encoding="utf-8")
        self._log = log
        env = {
            **os.environ,
            "QNA_REDIS_URL": self._redis_url,
            "QNA_ALLOWED_ORIGIN": self._origin,
        }
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "event_qna.relay:application",
                "--host",
                "127.0.0.1",
                "--port",
                str(self._port),
            ],
            cwd=_REPO_ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        self._proc = proc
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                log.close()
                self._log = None
                self._proc = None
                raise RuntimeError(
                    "the relay exited early; log tail: "
                    + (self._log_dir / "relay.log").read_text(errors="replace")[-2000:]
                )
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{self._port}/health/ready", timeout=2
                ) as response:
                    if response.status == 200:
                        return
            except Exception:
                time.sleep(0.2)
        self.stop()
        raise RuntimeError("the relay never became ready")

    def stop(self) -> None:
        if self._proc is None:
            return
        self._proc.terminate()
        try:
            self._proc.wait(5)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait(5)
        self._proc = None
        if self._log:
            self._log.close()
            self._log = None


class _OriginProxy:
    """The same-origin edge for the journey: /ws/qna/ upgrades tunnel to the
    relay, every other connection tunnels to the Django live server, so the
    page and the socket share one origin exactly like production's edge and
    the relay's Host+Origin same-origin check is exercised for real.
    """

    def __init__(self, live_port: int, relay_port: int) -> None:
        self.live_port = live_port
        self.relay_port = relay_port
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.port = 0
        self._server: asyncio.AbstractServer | None = None
        self._clients: set[asyncio.StreamWriter] = set()
        self._thread.start()
        if not self._ready.wait(10):
            raise RuntimeError("the origin proxy never started")

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._start())
        self._loop.run_forever()

    async def _start(self) -> None:
        self._server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        self._ready.set()

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._clients.add(writer)
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = await reader.read(4096)
            if not chunk:
                writer.close()
                return
            head += chunk
        first_line = head.split(b"\r\n", 1)[0]
        target_port = self.relay_port if b" /ws/" in first_line else self.live_port
        try:
            upstream_reader, upstream_writer = await asyncio.open_connection(
                "127.0.0.1", target_port
            )
        except Exception:
            # During a relay outage a socket attempt must fail visibly: the
            # page's onclose fires and the retry loop keeps dialing.
            writer.close()
            return
        upstream_writer.write(head)
        await asyncio.gather(
            self._pump(reader, upstream_writer),
            self._pump(upstream_reader, writer),
            return_exceptions=True,
        )
        for stream in (writer, upstream_writer):
            try:
                stream.close()
            except Exception:
                pass
        self._clients.discard(writer)

    async def _pump(self, src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
        try:
            while True:
                chunk = await src.read(65536)
                if not chunk:
                    return
                dst.write(chunk)
                await dst.drain()
        except Exception:
            pass

    def close(self) -> None:
        self._loop.call_soon_threadsafe(self._stop)
        self._thread.join(timeout=5)

    def _stop(self) -> None:
        if self._server:
            self._server.close()
        for writer in list(self._clients):
            writer.close()
        for task in asyncio.all_tasks(self._loop):
            task.cancel()
        self._loop.call_later(0.1, self._loop.stop)
