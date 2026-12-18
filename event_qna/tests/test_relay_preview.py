import asyncio
import base64
import json
import os
from contextlib import asynccontextmanager
from unittest import TestCase
from unittest.mock import patch

from event_qna import relay

TOPIC = "a" * 64


class PreviewTests(TestCase):
    def test_strict_channel_topic_and_canonical_base64(self):
        for data in (
            TOPIC,
            TOPIC + ":",
            TOPIC + ":plain text",
            TOPIC + ":Zm8=\n",
            TOPIC + ":Zm9=",
            TOPIC + ":AA-_",
            TOPIC + ":AA==:AA==",
            TOPIC.upper() + ":AA==",
            TOPIC[:-1] + ":AA==",
            TOPIC + ":é",
            TOPIC + ":" + "A" * (16384 + 4),
        ):
            with self.subTest(length=len(data)):
                self.assertIsNone(relay._hint(relay.PREVIEW_CHANNEL, data))
        valid = "A" * 16384
        self.assertEqual(relay._hint(relay.PREVIEW_CHANNEL, TOPIC + ":" + valid), (TOPIC, valid))
        self.assertIsNone(relay._hint(relay.CHANNEL, TOPIC + ":AA=="))
        self.assertIsNone(relay._hint("unknown", TOPIC))
        self.assertEqual(relay._hint(relay.CHANNEL, TOPIC), (TOPIC, None))

    def test_waits_for_both_channels_and_coalesces_newest_preview(self):
        # Django pickles each test case before sending it to a parallel worker.
        # Create the coroutine and its event loop only when the worker runs it.
        asyncio.run(asyncio.wait_for(self._check_preview_coalescing(), timeout=3))

    async def _check_preview_coalescing(self):
        feed = relay.ChangeFeed()
        messages: asyncio.Queue[dict[str, str] | None] = asyncio.Queue()
        output: asyncio.Queue[dict[str, str]] = asyncio.Queue()
        first_ack = asyncio.Event()
        resume = asyncio.Event()
        received = asyncio.Event()

        @asynccontextmanager
        async def connection(*args, **kwargs):
            yield self

        async def subscribe(*channels):
            self.assertEqual(channels, (relay.CHANNEL, relay.PREVIEW_CHANNEL))
            await messages.put({"type": "subscribe", "channel": relay.CHANNEL})

        async def listen():
            while (item := await messages.get()) is not None:
                yield item
                first_ack.set()
                if messages.empty():
                    received.set()

        async def send(frame):
            await output.put(frame)
            if frame.get("text") == '{"type":"ready"}':
                await resume.wait()

        self.pubsub = connection
        self.subscribe = subscribe
        self.listen = listen
        with (
            patch.dict(os.environ, QNA_REDIS_URL="redis://localhost"),
            patch.object(relay.aioredis, "from_url", connection),
        ):
            stream = asyncio.create_task(feed.stream(TOPIC, send))
            try:
                await first_ack.wait()
                self.assertFalse(feed.ready.is_set())
                await messages.put({"type": "subscribe", "channel": relay.PREVIEW_CHANNEL})
                self.assertEqual(await output.get(), {"type": "websocket.accept"})
                self.assertEqual((await output.get())["text"], '{"type":"ready"}')
                received.clear()
                for n in range(50):
                    preview = base64.b64encode(bytes([n]) * 64).decode()
                    await messages.put(
                        {
                            "type": "message",
                            "channel": relay.PREVIEW_CHANNEL,
                            "data": TOPIC + ":" + preview,
                        }
                    )
                await messages.put(
                    {
                        "type": "message",
                        "channel": relay.PREVIEW_CHANNEL,
                        "data": "b" * 64 + ":AA==",
                    }
                )
                await received.wait()
                resume.set()
                self.assertEqual(
                    json.loads((await output.get())["text"]),
                    {"type": "changed", "preview": preview},
                )
                # Queue both before yielding so a newer moderation event supersedes the preview.
                messages.put_nowait(
                    {"type": "message", "channel": relay.PREVIEW_CHANNEL, "data": TOPIC + ":AA=="}
                )
                messages.put_nowait({"type": "message", "channel": relay.CHANNEL, "data": TOPIC})
                self.assertEqual((await output.get())["text"], '{"type":"changed"}')
                await messages.put(None)
                await stream
                self.assertEqual(feed.listeners, {})
                self.assertTrue(output.empty())
            finally:
                stream.cancel()
                if feed.reader:
                    feed.reader.cancel()
                await asyncio.gather(stream, return_exceptions=True)
