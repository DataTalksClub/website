"""Server-side relay lifecycle: retryable closes and revocation resync hints.

The polling-removal contract: a connected socket only acts on pushed topic
hints, every server-initiated close on an accepted socket is retryable
(1013), and an access-relevant Event save pushes one hint for the room the
event resolves to, so a revoked participant resyncs instead of sitting in a
room they can no longer read.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager, suppress
from unittest.mock import patch

from asgiref.testing import ApplicationCommunicator
from community_base.events.models import EventSeries
from django.test import SimpleTestCase, TestCase, override_settings

from event_qna import realtime, relay, services
from event_qna.models import EventQnaSession
from event_qna.tests.test_qna_public_config import _embedded_config
from events import cohorts as events_cohorts
from events.lifecycle import ARCHIVED
from events.series_admin_services import (
    attach_event_to_series_admin,
    detach_event_from_series_admin,
)
from events.tests.cohort_fixtures import make_event


class RelayIdleCloseTests(SimpleTestCase):
    """Every close the relay sends on an accepted socket is retryable."""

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
        self.subscriptions: list[str] = []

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

    def socket(self, topic: str):
        return ApplicationCommunicator(
            relay.application,
            {
                "type": "websocket",
                "path": f"/ws/qna/{topic}/",
                "headers": [(b"host", b"testserver"), (b"origin", b"https://testserver")],
            },
        )

    async def test_idle_cap_closes_retryable(self):
        self.enterContext(patch.object(relay, "_IDLE_TIMEOUT_SECONDS", 0.01))
        ws = self.socket("a" * 64)
        await ws.send_input({"type": "websocket.connect"})
        self.assertEqual(await ws.receive_output(), {"type": "websocket.accept"})
        self.assertEqual(
            await ws.receive_output(), {"type": "websocket.send", "text": '{"type":"ready"}'}
        )
        # Neither the feed nor the client ends first: the idle cap fires and
        # must not tell a reconnecting client "normal closure".
        self.assertEqual(await ws.receive_output(), {"type": "websocket.close", "code": 1013})
        await self.messages.put(None)
        await ws.wait()
        if self.feed.reader is not None and not self.feed.reader.done():
            self.feed.reader.cancel()
            with suppress(asyncio.CancelledError):
                await self.feed.reader

    async def test_client_disconnect_closes_without_a_close_frame(self):
        ws = self.socket("b" * 64)
        await ws.send_input({"type": "websocket.connect"})
        self.assertEqual(await ws.receive_output(), {"type": "websocket.accept"})
        self.assertEqual(
            await ws.receive_output(), {"type": "websocket.send", "text": '{"type":"ready"}'}
        )
        await ws.send_input({"type": "websocket.disconnect"})
        self.assertTrue(await ws.receive_nothing(timeout=0.01))
        await ws.wait()
        await self.messages.put(None)
        if self.feed.reader is not None and not self.feed.reader.done():
            self.feed.reader.cancel()
            with suppress(asyncio.CancelledError):
                await self.feed.reader


@override_settings(QNA_WEBSOCKETS_ENABLED=True, QNA_REDIS_URL="redis://localhost")
class EventAccessChangeNotifyTests(TestCase):
    """An access-relevant Event save pushes one resync hint after commit."""

    def setUp(self):
        self.series = EventSeries.objects.create(name="Synthetic Relay Series", cadence="none")
        self.event = make_event("Synthetic Relay Series Kickoff")
        attach_event_to_series_admin(
            {"event": str(self.event.content_id)}, series_ref=self.series.pk
        )
        self.event.refresh_from_db()
        self.room = EventQnaSession.objects.get(series=self.series)

    def test_unpublish_hints_the_shared_series_room_topic(self):
        with patch.object(realtime, "_publisher") as publisher:
            with self.captureOnCommitCallbacks(execute=True):
                self.event.status = ARCHIVED
                self.event.save(update_fields=("status", "updated_at"))
        publisher.return_value.publish.assert_called_once_with(
            relay.CHANNEL, realtime._topic(self.room.pk)
        )

    def test_unrelated_narrow_save_publishes_nothing(self):
        with patch.object(realtime, "_publisher") as publisher:
            with self.captureOnCommitCallbacks(execute=True):
                self.event.title = "Synthetic Relay Series Kickoff (edited)"
                self.event.save(update_fields=("title", "updated_at"))
        publisher.return_value.publish.assert_not_called()

    def test_ordinary_full_save_resolves_no_room_and_publishes_nothing(self):
        """A save without ``update_fields`` is the ordinary write shape.

        It must stay free of the hint's costs: no room resolution (which the
        narrow saves pay only when an access field moved) and no publish.
        """

        with patch.object(events_cohorts, "resolve_qna_room") as resolve:
            resolve.side_effect = AssertionError("ordinary Event save resolved a QnA room")
            with patch.object(realtime, "_publisher") as publisher:
                with self.captureOnCommitCallbacks(execute=True):
                    self.event.title = "Synthetic Relay Series Kickoff (second)"
                    self.event.save()
        publisher.return_value.publish.assert_not_called()

    def _hinted_topics(self, publisher) -> set[str]:
        return {call.args[-1] for call in publisher.return_value.publish.call_args_list}

    def test_series_move_hints_the_old_room_topic_too(self):
        """Old listeners stranded on the previous topic resync once.

        The moved-out participant's resync read routes them into the room
        they now belong to — or, when the move also revoked them, ends their
        room through the access-loss path the client already handles.
        """

        destination = EventSeries.objects.create(
            name="Synthetic Relay Series Destination", cadence="none"
        )
        with patch.object(realtime, "_publisher") as publisher:
            with self.captureOnCommitCallbacks(execute=True):
                attach_event_to_series_admin(
                    {"event": str(self.event.content_id)}, series_ref=destination.pk
                )
        hinted = self._hinted_topics(publisher)
        destination_room = EventQnaSession.objects.get(series=destination)
        self.assertIn(realtime._topic(destination_room.pk), hinted)
        self.assertIn(realtime._topic(self.room.pk), hinted)

    def test_detaching_an_occurrence_hints_the_old_series_room(self):
        with patch.object(realtime, "_publisher") as publisher:
            with self.captureOnCommitCallbacks(execute=True):
                detach_event_from_series_admin(
                    {"event": str(self.event.content_id)}, series_ref=self.series.pk
                )
        self.assertIn(realtime._topic(self.room.pk), self._hinted_topics(publisher))

    def test_same_series_position_save_hints_one_topic_only(self):
        """Re-attaching to the same series (a position move) is no room move.

        The save names the series fields, so the prior identity is read, but
        it equals the current one: the shared room topic is hinted once and
        no old-room topic exists to hint.
        """

        with patch.object(realtime, "_publisher") as publisher:
            with self.captureOnCommitCallbacks(execute=True):
                self.event.refresh_from_db()
                self.event.save(update_fields=["event_series"])
        self.assertEqual(self._hinted_topics(publisher), {realtime._topic(self.room.pk)})

    def test_same_series_position_reattach_is_a_noop_and_publishes_nothing(self):
        """Re-attaching at the same position is a no-op: no duplicate hint."""

        with patch.object(realtime, "_publisher") as publisher:
            with self.captureOnCommitCallbacks(execute=True):
                attach_event_to_series_admin(
                    {"event": str(self.event.content_id), "position": "1"},
                    series_ref=self.series.pk,
                )
        publisher.return_value.publish.assert_not_called()

    def test_presenter_and_public_share_one_series_topic(self):
        public = _embedded_config(self.client.get(services.event_qna_path(self.event) + "/"))
        grant = services.create_cohost(self.event.pk, actor_ref="test", name="topic-host")
        self.client.post(grant["join_url"], {"passcode": grant["passcode"]}, secure=True)
        present = _embedded_config(
            self.client.get(services.event_qna_path(self.event) + "/present/", secure=True)
        )
        self.assertRegex(present["ws_path"], r"^/ws/qna/[0-9a-f]{64}/$")
        self.assertEqual(present["ws_path"], public["ws_path"])
        self.assertEqual(present["ws_path"], realtime.socket_path(self.room.pk))
