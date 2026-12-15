"""Standalone change-hint relay. No Django initialization, cookies or database access.

Run one ASGI worker with QNA_REDIS_URL and QNA_ALLOWED_ORIGIN set. Preserve
the browser Host and Origin on /ws/qna/ upgrades. GET /health/ready waits
for the Redis subscribe acknowledgement. Only the HTTP service can derive
a room's opaque topic. It advertises the path on authorized page renders
unless QNA_WEBSOCKETS_ENABLED is false or no Redis URL is configured.
"""

from __future__ import annotations

import asyncio
import os
import re
from collections import defaultdict
from typing import Any
from urllib.parse import urlsplit

from redis import asyncio as aioredis

CHANNEL = "dtc:qna:changed:v1"
_PATH = re.compile(r"/ws/qna/([a-f0-9]{64})/")


class ChangeFeed:
    """One Redis subscription per ASGI process, one pending bit per socket."""

    def __init__(self) -> None:
        self.listeners: dict[str, set[asyncio.Event]] = defaultdict(set)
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
                await subscription.subscribe(CHANNEL)
                async for message in subscription.listen():
                    if message["type"] == "subscribe":
                        self.ready.set()
                    elif message["type"] == "message":
                        for pending in self.listeners.get(message["data"], ()):
                            pending.set()
        except Exception:
            # Lose the socket with the upstream feed so clients resume HTTP.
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
        pending = asyncio.Event()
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
                    await send({"type": "websocket.send", "text": '{"type":"changed"}'})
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
    """No client commands, no session cookies, no question or identity payloads."""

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
            {stream, incoming}, timeout=3600, return_when=asyncio.FIRST_COMPLETED
        )
        if incoming in done and incoming.result()["type"] == "websocket.disconnect":
            return
        await send({"type": "websocket.close", "code": 1013 if stream in done else 1000})
    finally:
        stream.cancel()
        incoming.cancel()
        await asyncio.gather(stream, incoming, return_exceptions=True)
