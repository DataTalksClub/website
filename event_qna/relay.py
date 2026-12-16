"""Standalone change-hint relay. No Django initialization, cookies or database access.

Run one ASGI worker with QNA_REDIS_URL and QNA_ALLOWED_ORIGIN set. Preserve
the browser Host and Origin on /ws/qna/ upgrades. GET /health/ready waits
for the Redis subscribe acknowledgement. Only the HTTP service can derive
a room's opaque topic. It advertises the path on authorized page renders
unless QNA_WEBSOCKETS_ENABLED is false or no Redis URL is configured.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
from collections import defaultdict
from typing import Any
from urllib.parse import urlsplit

from redis import asyncio as aioredis

CHANNEL = "dtc:qna:changed:v1"
PREVIEW_CHANNEL = CHANNEL + ":preview"
_MAX_PREVIEW = 16 * 1024
_TOPIC = re.compile(r"[a-f0-9]{64}")
_PATH = re.compile(r"/ws/qna/([a-f0-9]{64})/")
# The idle cap exists so a half-open socket cannot hold a listener slot
# forever. Protocol-level keepalive pings (uvicorn --ws-ping-interval 20
# --ws-ping-timeout 20 in production) already drop dead peers sooner.
_IDLE_TIMEOUT_SECONDS = 3600.0


class _Pending(asyncio.Event):
    """Hold only the newest encrypted preview while the socket is busy."""

    preview: str | None = None


def _hint(channel: str, data: str) -> tuple[str, str | None] | None:
    if channel == CHANNEL and _TOPIC.fullmatch(data):
        return data, None
    if channel != PREVIEW_CHANNEL or len(data) > 65 + _MAX_PREVIEW:
        return None
    topic, _, preview = data.partition(":")
    if not _TOPIC.fullmatch(topic) or not preview:
        return None
    try:
        decoded = base64.b64decode(preview, validate=True)
    except ValueError:
        return None
    if base64.b64encode(decoded).decode("ascii") != preview:
        return None
    return topic, preview


class ChangeFeed:
    """One Redis subscription per ASGI process, one pending hint per socket."""

    def __init__(self) -> None:
        self.listeners: dict[str, set[_Pending]] = defaultdict(set)
        self.ready = asyncio.Event()
        self.reader: asyncio.Task[None] | None = None

    async def _read(self) -> None:
        try:
            async with (
                aioredis.from_url(
                    os.environ["QNA_REDIS_URL"], socket_connect_timeout=3, decode_responses=True
                ) as client,
                client.pubsub() as subscription,
            ):
                waiting = {CHANNEL, PREVIEW_CHANNEL}
                await subscription.subscribe(CHANNEL, PREVIEW_CHANNEL)
                async for message in subscription.listen():
                    if message["type"] == "subscribe":
                        waiting.discard(message["channel"])
                        if not waiting:
                            self.ready.set()
                    elif message["type"] == "message":
                        hint = _hint(message["channel"], message["data"])
                        if hint is None:
                            continue
                        topic, preview = hint
                        for pending in self.listeners.get(topic, ()):
                            # A later moderation hint must cancel an unsent preview.
                            pending.preview = preview
                            pending.set()
        except Exception:
            # Lose the socket with the upstream feed so clients reconnect and
            # resync; the feed restarts on the first reconnection.
            pass
        finally:
            self.ready.set()
            for group in self.listeners.values():
                for pending in group:
                    pending.set()

    async def subscribe(self) -> asyncio.Task[None]:
        if self.reader is None or self.reader.done():
            self.ready = asyncio.Event()
            self.reader = asyncio.create_task(self._read())
        reader = self.reader
        await asyncio.wait_for(self.ready.wait(), timeout=5)
        return reader

    async def stream(self, topic: str, send: Any) -> None:
        pending = _Pending()
        self.listeners[topic].add(pending)
        try:
            reader = await self.subscribe()
            if reader.done():
                return
            await send({"type": "websocket.accept"})
            await send({"type": "websocket.send", "text": '{"type":"ready"}'})
            while not reader.done():
                await pending.wait()
                pending.clear()
                if not reader.done():
                    payload = {"type": "changed"}
                    if pending.preview is not None:
                        payload["preview"] = pending.preview
                        pending.preview = None
                    await send(
                        {
                            "type": "websocket.send",
                            "text": json.dumps(payload, separators=(",", ":")),
                        }
                    )
        finally:
            self.listeners[topic].discard(pending)
            if not self.listeners[topic]:
                del self.listeners[topic]


_feed = ChangeFeed()


def _same_origin(scope: dict[str, Any], origin: str) -> bool:
    headers = dict(scope["headers"])
    return headers.get(b"origin") == origin.encode("ascii") and headers.get(b"host") == urlsplit(
        origin
    ).netloc.encode("ascii")


async def application(scope: dict[str, Any], receive: Any, send: Any) -> None:
    """No client commands, no session cookies, no plaintext questions or identities."""

    origin = os.getenv("QNA_ALLOWED_ORIGIN", "").rstrip("/")
    configured = bool(os.getenv("QNA_REDIS_URL") and origin)
    if scope["type"] == "http":
        status = 404
        if scope["path"] == "/health/ready":
            status = 503
            if configured:
                try:
                    reader = await _feed.subscribe()
                except TimeoutError:
                    pass
                else:
                    if not reader.done():
                        status = 200
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b""})
        return
    if scope["type"] != "websocket":
        raise ValueError("Unsupported ASGI scope")
    if (await receive())["type"] != "websocket.connect":
        return
    match = _PATH.fullmatch(scope["path"])
    if not configured or match is None or not _same_origin(scope, origin):
        await send({"type": "websocket.close", "code": 1008})
        return
    stream = asyncio.create_task(_feed.stream(match[1], send))
    incoming = asyncio.create_task(receive())
    try:
        done, _ = await asyncio.wait(
            {stream, incoming}, timeout=_IDLE_TIMEOUT_SECONDS, return_when=asyncio.FIRST_COMPLETED
        )
        if incoming in done and incoming.result()["type"] == "websocket.disconnect":
            return
        # Every close this relay sends on an accepted socket is retryable:
        # the socket carries no client state, so the safest client action
        # after any server close is to reconnect and resync over HTTP.
        await send({"type": "websocket.close", "code": 1013})
    finally:
        stream.cancel()
        incoming.cancel()
        await asyncio.gather(stream, incoming, return_exceptions=True)
