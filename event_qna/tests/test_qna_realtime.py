"""Contract tests for the opaque Q&A hint channel and HTTP fallback."""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from unittest.mock import patch

from asgiref.testing import ApplicationCommunicator
from django.db import transaction
from django.test import SimpleTestCase, TestCase, override_settings

from event_qna import realtime, relay, services


@override_settings(QNA_WEBSOCKETS_ENABLED=True, QNA_REDIS_URL="redis://localhost")
class ChangeNotificationTests(TestCase):
    def test_only_committed_room_changes_publish_the_public_topic(self):
        with patch.object(realtime, "_publisher") as publisher:
            with self.captureOnCommitCallbacks(execute=True):
                services._invalidate_poll_state_for_session("room-a")
                with transaction.atomic():
                    services._invalidate_poll_state_for_session("rolled-back")
                    transaction.set_rollback(True)
                publisher.assert_not_called()
            path = realtime.socket_path("room-a")
            assert path is not None
            topic = path.split("/")[-2]
            publisher.return_value.publish.assert_called_once_with(relay.CHANNEL, topic)

    def test_rewarmed_old_snapshot_is_removed_before_publish(self):
        stale = {"session_pk": "room-a", "revision": 3}
        services.store_cached_poll_state("123", stale)
        observed = []
        with patch.object(realtime, "_publisher") as publisher:
            publisher.return_value.publish.side_effect = lambda *_: observed.append(
                services.get_cached_poll_state("123")
            )
            with self.captureOnCommitCallbacks(execute=True):
                services._invalidate_poll_state_for_session("room-a")
                self.assertIsNone(services.get_cached_poll_state("123"))
                services.store_cached_poll_state("123", stale)
                self.assertEqual(services.get_cached_poll_state("123"), stale)
        self.assertEqual(observed, [None])

    def test_publish_failure_does_not_fail_the_write(self):
        with patch.object(realtime, "_publisher", side_effect=ConnectionError):
            with self.captureOnCommitCallbacks(execute=True):
                services._invalidate_poll_state_for_session("room-a")

    @override_settings(QNA_WEBSOCKETS_ENABLED=False)
    def test_switch_removes_socket_and_publisher(self):
        self.assertIsNone(realtime.socket_path("room-a"))
        with self.captureOnCommitCallbacks() as callbacks:
            services._invalidate_poll_state_for_session("room-a")
        self.assertEqual(callbacks, [])


class RelayTests(SimpleTestCase):
    def setUp(self):
        self.feed = relay.ChangeFeed()
        self.enterContext(patch.object(relay, "_feed", self.feed))
        self.enterContext(
            patch.dict(
                os.environ,
                QNA_REDIS_URL="redis://localhost",
                QNA_ALLOWED_ORIGIN="https://testserver",
            )
        )
        self.messages: asyncio.Queue[dict[str, str] | None] = asyncio.Queue()
        self.subscriptions = []

        @asynccontextmanager
        async def connection(*args, **kwargs):
            yield self

        self.pubsub = connection
        self.enterContext(patch.object(relay.aioredis, "from_url", connection))

    async def subscribe(self, *channels):
        self.subscriptions.extend(channels)
        for channel in channels:
            await self.messages.put({"type": "subscribe", "channel": channel})

    async def listen(self):
        while (item := await self.messages.get()) is not None:
            yield item

    def socket(self, topic, origin=b"https://testserver"):
        return ApplicationCommunicator(
            relay.application,
            {
                "type": "websocket",
                "path": f"/ws/qna/{topic}/",
                "headers": [(b"host", b"testserver"), (b"origin", origin)],
            },
        )

    async def test_untrusted_or_malformed_subscription_never_opens_redis(self):
        for ws in (self.socket("a" * 64, b"https://foreign.test"), self.socket("unknown")):
            await ws.send_input({"type": "websocket.connect"})
            self.assertEqual(await ws.receive_output(), {"type": "websocket.close", "code": 1008})
            await ws.wait()
        self.assertEqual(self.subscriptions, [])

    async def test_subscribe_before_ready_and_fan_out_only_to_the_right_room(self):
        connections = [self.socket(key * 64) for key in ("a", "a", "b")]
        for ws in connections:
            await ws.send_input({"type": "websocket.connect"})
            self.assertEqual(await ws.receive_output(), {"type": "websocket.accept"})
            self.assertEqual(
                await ws.receive_output(), {"type": "websocket.send", "text": '{"type":"ready"}'}
            )
        self.assertEqual(self.subscriptions, [relay.CHANNEL, relay.PREVIEW_CHANNEL])
        await self.messages.put({"type": "message", "channel": relay.CHANNEL, "data": "a" * 64})
        for ws in connections[:2]:
            self.assertEqual(
                await ws.receive_output(), {"type": "websocket.send", "text": '{"type":"changed"}'}
            )
        await self.messages.put(
            {"type": "message", "channel": relay.PREVIEW_CHANNEL, "data": "a" * 64 + ":AA=="}
        )
        for ws in connections[:2]:
            self.assertEqual(
                await ws.receive_output(),
                {"type": "websocket.send", "text": '{"type":"changed","preview":"AA=="}'},
            )
        self.assertTrue(await connections[2].receive_nothing(timeout=0.01))
        await connections[2].send_input({"type": "websocket.disconnect"})
        await connections[2].wait()
        await self.messages.put(None)
        for ws in connections[:2]:
            self.assertEqual(await ws.receive_output(), {"type": "websocket.close", "code": 1013})
            await ws.wait()
        self.assertEqual(self.feed.listeners, {})
