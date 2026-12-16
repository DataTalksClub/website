"""Exercise the actual presenter scripts with a controlled HTTP and socket peer."""

from __future__ import annotations

import base64
import json
import secrets
from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from playwright.sync_api import Browser, Page, Route, WebSocketRoute, expect

pytestmark = pytest.mark.full

STATIC = Path(__file__).resolve().parents[1] / "event_qna/static/events/qna"
ORIGIN = "https://127.0.0.1:9443"
SOCKET_PATH = "/ws/qna/" + "a" * 64 + "/"
PRESENTER = """
<p id="qna-banner"></p><h2 id="qna-present-heading"></h2>
<p id="qna-empty"></p><ol id="qna-list"></ol>
<div id="qna-present-back"><button></button></div>
<div id="qna-present-restore"><button></button></div>
<template id="qna-present-question">
  <p class="qna-question-text"></p><p class="qna-meta"></p>
  <p class="qna-item-note"></p><button name="spotlight"></button>
  <button name="hide"></button>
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
        sockets[0].send('{"type":"ready"}')
        expect(question).to_have_text("Snapshot 2")
        assert "known_etag=" in reads[-1]
        page.clock.run_for(30_000)
        assert len(reads) == 2
        # Stop virtual time. A delayed fetch cannot complete until the clock advances.
        page.clock.pause_at(datetime.fromtimestamp(page.evaluate("Date.now()") / 1000 + 1, UTC))
        sockets[0].send('{"type":"changed"}')
        expect(question).to_have_text("Snapshot 3")
        assert len(reads) == 3
        page.clock.resume()
        sockets[0].close()
        expect(question).to_have_text("Snapshot 4")
        page.clock.fast_forward(3100)
        expect(question).to_have_text("Snapshot 5")
        assert len(sockets) == 2
        sockets[1].send('{"type":"ready"}')
        expect(question).to_have_text("Snapshot 6")
        before = len(reads)
        page.clock.run_for(30_000)
        assert len(reads) == before
        page.clock.fast_forward(31_000)
        expect(question).to_have_text("Snapshot 7")


@pytest.mark.parametrize("path", [None, "//other.invalid/ws/qna/", "https://other.invalid/socket"])
def test_missing_or_untrusted_socket_uses_http_only(browser: Browser, path: str | None) -> None:
    with browser.new_page() as page:
        reads, sockets = _present(page, path)
        page.clock.fast_forward(3100)
        expect(page.locator(".qna-question-text")).to_have_text("Snapshot 2")
        assert len(reads) == 2
        assert not sockets


def test_unready_socket_keeps_polling_and_limits_retries(browser: Browser) -> None:
    with browser.new_page() as page:
        reads, sockets = _present(page, SOCKET_PATH)
        # TCP open alone does not mean the room subscription succeeded.
        page.clock.fast_forward(3100)
        expect(page.locator(".qna-question-text")).to_have_text("Snapshot 2")
        for attempt in range(6):
            assert len(sockets) == attempt + 1
            sockets[-1].close()
            page.evaluate("() => new Promise(resolve => setTimeout(resolve, 0))")
            page.clock.fast_forward(32_000)
            page.wait_for_function(
                "n => document.querySelector('.qna-question-text').textContent === 'Snapshot ' + n",
                arg=attempt + 3,
                timeout=3000,
            )
        assert len(sockets) == 6
        assert len(reads) == 8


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


def test_idle_audience_shares_a_staggered_room_refresh_window(browser: Browser) -> None:
    room_offset = int("aaaaaaaa", 16) % 60_000
    with browser.new_page() as page:
        reads, sockets = _present(page, SOCKET_PATH, script_name="room.js")
        now = page.evaluate("Date.now()")
        # Enter the room 45 seconds before its assigned minute slot.
        start = (now // 60_000 + 2) * 60_000 + room_offset - 45_000
        # Advance the clock without firing the fallback and handshake timers.
        page.clock.set_system_time(datetime.fromtimestamp(start / 1000, UTC))
        sockets[0].send('{"type":"ready"}')
        question = page.locator(".qna-question-text")
        expect(question).to_have_text("Snapshot 2")
        page.clock.run_for(44_000)
        assert len(reads) == 2
        page.clock.run_for(5000)
        expect(question).to_have_text("Snapshot 3")
        assert "known_etag=" in reads[-1]
        page.clock.run_for(55_000)
        assert len(reads) == 3
        page.clock.run_for(5000)
        expect(question).to_have_text("Snapshot 4")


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
        page.clock.run_for(7000)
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
        page.clock.run_for(7000)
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
