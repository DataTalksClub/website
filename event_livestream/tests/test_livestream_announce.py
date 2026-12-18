"""Pre-start Slack announcement: timing, filters, text and idempotent delivery.

Everything here is synthetic: Dapier, Slack and Dapier's token route are fakes,
so no test can reach YouTube, Zoom, Dapier or any Slack channel.
"""

from __future__ import annotations

import json
from datetime import timedelta
from io import StringIO
from typing import Any
from unittest.mock import patch

import requests
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from event_livestream import announce, dapier, jobs, slack
from event_livestream.models import EventLivestream
from event_livestream.services import configure_livestream
from events.tests.cohort_fixtures import make_event

WATCH_ID = "abcDeFG1234"
WATCH = f"https://www.youtube.com/watch?v={WATCH_ID}"
CHANNEL = "C01BQC114P2"
TS = "1700000000.000100"
BOT = slack.Bot("U01BOT0001", "B01BOT0001", "T01TEAM001")
SETTINGS = {
    "EVENT_LIVESTREAM_DAPIER_URL": "https://dapier.example.invalid",
    "EVENT_LIVESTREAM_DAPIER_TOKEN": "x" * 40,
    "EVENT_LIVESTREAM_ANNOUNCE_ENABLED": True,
    "EVENT_LIVESTREAM_ANNOUNCE_CHANNEL": CHANNEL,
    "EVENT_LIVESTREAM_SLACK_CONNECTION": "slack",
    "SLACK_WORKSPACE_ID": "T01TEAM001",
    "EVENT_LIVESTREAM_ANNOUNCE_SITE_URL": "https://datatalks.club",
}


class Response:
    def __init__(self, status_code: int, body: Any, headers: dict[str, str] | None = None):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}

    def json(self) -> Any:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class Web:
    """Dapier's token route and Slack's Web API, with an in-memory channel."""

    def __init__(self) -> None:
        self.posts: list[dict[str, str]] = []
        self.sent: list[dict[str, str]] = []
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.history: list[dict[str, Any]] = []
        self.team_id = "T01TEAM001"
        self.token_status = 200
        self.post_answer: Any = None
        self.has_more = False

    @staticmethod
    def _stored(text: str) -> dict[str, Any]:
        # Slack hands a posted bare URL back wrapped in angle brackets.
        return {"user": BOT.user_id, "text": text.replace(WATCH, f"<{WATCH}>"), "ts": TS}

    def __call__(self, url: str, **kwargs: Any) -> Response:
        data = dict(kwargs.get("data") or {})
        self.requests.append((url, {k: v for k, v in kwargs.items() if k != "headers"}))
        if url.endswith("/api/agent/token"):
            return Response(self.token_status, {"access_token": "xoxb-synthetic-bot-token"})
        if url.endswith("/auth.test"):
            return Response(
                200,
                {"ok": True, "user_id": BOT.user_id, "bot_id": BOT.bot_id, "team_id": self.team_id},
            )
        if url.endswith("/conversations.history"):
            return Response(200, {"ok": True, "messages": self.history, "has_more": self.has_more})
        if url.endswith("/conversations.info"):
            return Response(
                200,
                {
                    "ok": True,
                    "channel": {"id": CHANNEL, "name": "announcements", "is_member": True},
                },
            )
        if url.endswith("/chat.postMessage"):
            self.posts.append(data)
            answer = self.post_answer
            if isinstance(answer, Exception):
                # The request reached Slack and landed; the answer did not.
                self.sent.append(data)
                self.history.insert(0, self._stored(data["text"]))
                raise answer
            if isinstance(answer, Response):
                # Slack answered: the message was not posted.
                return answer
            if isinstance(answer, dict):
                return Response(answer.get("status", 200), answer["body"], answer.get("headers"))
            self.sent.append(data)
            self.history.insert(0, self._stored(data["text"]))
            return Response(200, {"ok": True, "channel": data["channel"], "ts": TS})
        raise AssertionError(f"unexpected request {url}")


class Observation:
    """Dapier's read-only ``check`` for the exact prepared broadcast."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.answer: dict[str, Any] = {"life_cycle_status": "ready"}

    def __call__(self, op: str, payload: dict[str, Any], **_: Any) -> dict[str, Any]:
        assert op == "check", f"the announcement may only read, never {op}"
        self.calls.append(payload)
        return {
            "watch_url": WATCH,
            "privacy": "public",
            **self.answer,
        }

    def live(self) -> None:
        self.answer = {
            "life_cycle_status": "live",
            "stream_status": "active",
            "health_status": "good",
        }


@override_settings(**SETTINGS)
class AnnouncementTests(TestCase):
    def setUp(self) -> None:
        self.now = timezone.now()
        self.start = self.now.replace(microsecond=0) + timedelta(minutes=20)
        self.event = make_event(
            "Practical Data Workflows",
            description="Putting AI to work on real data. A second sentence follows here.",
        )
        self._schedule(self.event, self.start)
        self.web = Web()
        self.observation = Observation()
        for target, name, replacement in (
            (dapier, "call", self.observation),
            (slack.requests, "post", self.web),
        ):
            patcher = patch.object(target, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        alerts = patch("accounts.services.newsletter_sync_health.send_ops_alert")
        self.alert = alerts.start()
        self.addCleanup(alerts.stop)

    def _schedule(self, event, start) -> None:
        event.start_datetime = start
        event.end_datetime = start + timedelta(hours=1)
        event.save(update_fields=("start_datetime", "end_datetime"))

    def _prepared(self, event=None, **fields: Any) -> EventLivestream:
        event = event or self.event
        configure_livestream(
            {"mode": "auto", "zoom_meeting_id": "81234567890"}, event_id=event.content_id
        )
        row = EventLivestream.objects.get(event=event)
        row.broadcast_id = WATCH_ID
        row.stream_id = "stream-1"
        row.watch_url = WATCH
        row.provider_ready = True
        row.prepared_for_start = event.start_datetime
        row.state = EventLivestream.State.PREPARED
        for name, value in fields.items():
            setattr(row, name, value)
        row.save()
        return row

    def _tick(self, at=None) -> dict[str, int]:
        # Like every live transport, the announcement only runs in production.
        with (
            override_settings(ENVIRONMENT="production"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            return announce.reconcile_due(at or self.start)

    def _run(self, at) -> dict[str, int]:
        with override_settings(ENVIRONMENT="production"):
            return announce.reconcile_due(at)

    def _row(self, event=None) -> EventLivestream:
        return EventLivestream.objects.get(event=event or self.event)

    def _text(self, headline: str, title: str = "Practical Data Workflows") -> str:
        return f"{headline}\n\n{title}\n\nLink: {WATCH}"

    # --- copy ---------------------------------------------------------------

    def test_text_is_headline_title_and_the_prepared_watch_link(self) -> None:
        cases = [
            (timedelta(minutes=5), "Starting in 5 minutes on our YouTube channel!"),
            (timedelta(minutes=4, seconds=1), "Starting in 5 minutes on our YouTube channel!"),
            (timedelta(minutes=4), "Starting in 4 minutes on our YouTube channel!"),
            (timedelta(seconds=61), "Starting in 2 minutes on our YouTube channel!"),
            (timedelta(minutes=1), "Starting in 1 minute on our YouTube channel!"),
            (timedelta(seconds=1), "Starting in 1 minute on our YouTube channel!"),
            (timedelta(0), "Starting now on our YouTube channel!"),
            (-timedelta(minutes=3), "Starting now on our YouTube channel!"),
            # A claim can never be earlier than the lead; the wording is capped anyway.
            (timedelta(minutes=9), "Starting in 5 minutes on our YouTube channel!"),
        ]
        for left, headline in cases:
            with self.subTest(left=left):
                self.assertEqual(
                    announce.announcement_text(self.event, WATCH, self.start - left),
                    self._text(headline),
                )

    def test_title_markup_is_escaped(self) -> None:
        event = make_event("R&D <Talk>")
        self._schedule(event, self.start)
        self.assertEqual(
            announce.announcement_text(event, WATCH, self.start - timedelta(minutes=5)),
            self._text("Starting in 5 minutes on our YouTube channel!", "R&amp;D &lt;Talk&gt;"),
        )

    # --- timing -------------------------------------------------------------

    def test_nothing_happens_before_five_minutes_to_the_start(self) -> None:
        self._prepared()
        self._tick(self.start - timedelta(minutes=30))
        early = self.start - timedelta(minutes=5, seconds=1)
        self.assertEqual(self._run(early), {"rows": 0, "claimed": 0})
        # Even handed the row directly, the tick leaves it alone.
        row = self._row()
        announce.advance(row, early, budget=[0])
        self.assertEqual(self._row().announcement_state, "")
        self.assertEqual(self.observation.calls, [])
        self.assertEqual(self.web.requests, [])

    def test_posts_once_five_minutes_before_the_start_without_waiting_for_live(self) -> None:
        self._prepared()
        # The host has not started the stream: YouTube still reports ``ready``.
        at = self.start - timedelta(minutes=5)
        self._tick(at)
        row = self._row()
        self.assertEqual(row.announcement_state, "sent")
        self.assertEqual(row.announcement_receipt, f"{CHANNEL}:{TS}")
        self.assertEqual(row.announcement_claimed_at, at)
        self.assertIsNone(row.live_observed_at)
        # The T-10 notice reconcile reads ``live_at`` as its stop signal.
        self.assertIsNone(row.live_at)
        self.assertEqual(
            self.observation.calls, [{"broadcast_id": WATCH_ID, "stream_id": "stream-1"}]
        )
        post = self.web.posts[0]
        self.assertEqual(post["channel"], CHANNEL)
        self.assertEqual((post["unfurl_links"], post["unfurl_media"]), ("true", "true"))
        self.assertEqual(post["text"], self._text("Starting in 5 minutes on our YouTube channel!"))
        # A reconnect, a second worker or a later tick never posts again.
        self.observation.live()
        self._tick(self.start - timedelta(minutes=4))
        self._tick(self.start + timedelta(minutes=1))
        self.assertEqual(len(self.web.posts), 1)
        self.assertEqual(len(self.observation.calls), 1)
        mint = self.web.requests[0][1]["json"]
        self.assertEqual(mint, {"connection_id": "slack", "agent": "dtc-website-livestream"})

    def test_an_already_live_broadcast_is_announced_too(self) -> None:
        self._prepared()
        self.observation.live()
        self._tick(self.start - timedelta(minutes=1))
        self.assertEqual(
            self.web.posts[0]["text"], self._text("Starting in 1 minute on our YouTube channel!")
        )

    def test_late_claim_inside_the_grace_says_starting_now(self) -> None:
        self._prepared()
        self._tick(self.start + announce.LATE_GRACE)
        row = self._row()
        self.assertEqual(row.announcement_state, "sent")
        self.assertEqual(
            self.web.posts[0]["text"], self._text("Starting now on our YouTube channel!")
        )

    def test_unclaimed_row_expires_after_the_grace(self) -> None:
        self._prepared()
        self.observation.live()
        self._tick(self.start + announce.LATE_GRACE + timedelta(seconds=1))
        row = self._row()
        self.assertEqual((row.announcement_state, row.announcement_error), ("expired", ""))
        self.assertEqual(self.observation.calls, [])
        self.assertEqual(self.web.requests, [])
        # Terminal: no later tick looks at it again.
        self._tick(self.start + timedelta(minutes=10))
        self.assertEqual(self.web.requests, [])
        later = make_event("Long over", days=3)
        self._schedule(later, self.now - timedelta(hours=3))
        self._prepared(later)
        self._run(self.now)
        self.assertEqual(self._row(later).announcement_state, "expired")

    def test_finished_broadcast_is_skipped(self) -> None:
        for index, word in enumerate(("complete", "revoked")):
            event = make_event(f"Over {word}", days=2)
            self._schedule(event, self.start + timedelta(minutes=index))
            self._prepared(event)
            self.observation.answer = {"life_cycle_status": word}
            self._tick(self.start + timedelta(minutes=index))
            row = self._row(event)
            self.assertEqual(
                (row.announcement_state, row.announcement_error),
                ("skipped", "broadcast_finished"),
                word,
            )
        self.assertEqual(self.web.requests, [])

    def test_window_end_closes_an_unresolved_claim_without_another_post(self) -> None:
        self._prepared()
        self.observation.live()
        self.web.post_answer = requests.Timeout("synthetic")
        self._tick(self.start)
        self.assertEqual(self._row().announcement_state, "ambiguous")
        self.web.history = []
        self._tick(self.start + timedelta(minutes=61))
        row = self._row()
        self.assertEqual(
            (row.announcement_state, row.announcement_error), ("failed", "window_closed")
        )
        self.assertEqual(len(self.web.posts), 1)
        self.alert.assert_called_once()

    def _case(self, title: str, minutes: float, **fields: Any) -> EventLivestream:
        event = make_event(title, days=2)
        self._schedule(event, self.start + timedelta(minutes=minutes))
        return self._prepared(event, **fields)

    def test_ineligible_rows_are_never_announced(self) -> None:
        cases = [
            self._case("Unlisted stream", 1, privacy="unlisted"),
            self._case("Manual stream", 2, mode="manual"),
            self._case("Other link", 3, watch_url="https://www.youtube.com/watch?v=otherVideo1"),
            self._case("Stale preparation", 4, prepared_for_start=self.start - timedelta(days=1)),
            self._case("Livestream test", 5),
        ]
        cancelled = self._case("Cancelled stream", 6)
        cancelled.event.status = "cancelled"
        cancelled.event.save(update_fields=("status",))
        self.observation.live()
        self._tick(self.start + timedelta(minutes=6))
        # An unlisted or manual row is never looked at; a due but
        # ineligible one is closed with its reason and never looked at again.
        expected_states = [
            ("", ""),
            ("", ""),
            ("skipped", "foreign-link"),
            ("skipped", "not-prepared"),
            ("skipped", "test-event"),
        ]
        for row, expected in zip(cases, expected_states, strict=True):
            current = self._row(row.event)
            self.assertEqual(
                (current.announcement_state, current.announcement_error), expected, row.event.title
            )
        cancelled_row = self._row(cancelled.event)
        self.assertEqual(
            (cancelled_row.announcement_state, cancelled_row.announcement_error),
            ("skipped", "not-published"),
        )
        self.assertEqual(self.web.requests, [])
        self.assertEqual(self.observation.calls, [])

    def test_provider_privacy_and_identity_are_rechecked(self) -> None:
        self._prepared()
        self.observation.live()
        self.observation.answer["privacy"] = "unlisted"
        self._tick(self.start)
        self.assertEqual(self._row().announcement_error, "not-public")
        other = make_event("Other broadcast", days=2)
        self._schedule(other, self.start + timedelta(minutes=3))
        self._prepared(other)
        self.observation.answer["privacy"] = "public"
        self.observation.answer["watch_url"] = "https://www.youtube.com/watch?v=unrelated01"
        self._tick(self.start + timedelta(minutes=3))
        self.assertEqual(self._row(other).announcement_error, "other-broadcast")
        self.assertEqual(self.web.requests, [])

    def test_disabled_switch_and_missing_configuration_do_nothing(self) -> None:
        self._prepared()
        self.observation.live()
        with override_settings(EVENT_LIVESTREAM_ANNOUNCE_ENABLED=False):
            self.assertEqual(announce.reconcile_due(self.start), {"disabled": 1})
        with override_settings(EVENT_LIVESTREAM_SLACK_CONNECTION=""):
            self.assertEqual(announce.reconcile_due(self.start), {"disabled": 1})
        # Outside production nothing is read or posted.
        with override_settings(ENVIRONMENT="development"):
            self.assertEqual(announce.reconcile_due(self.start), {"disabled": 1})
        self.assertEqual(self.observation.calls, [])

    def test_development_reports_production_but_is_told_apart_by_its_site_url(self) -> None:
        self._prepared()
        self.observation.live()
        with (
            override_settings(ENVIRONMENT="production"),
            patch.object(announce, "site_url", return_value="https://dev.datatalks.club"),
        ):
            self.assertFalse(announce.enabled())
            self.assertEqual(announce.reconcile_due(self.start), {"disabled": 1})
        self.assertEqual(self.observation.calls, [])
        self.assertEqual(self.web.requests, [])

    # --- delivery -----------------------------------------------------------

    def test_lost_answer_is_read_back_and_never_posted_twice(self) -> None:
        self._prepared()
        self.observation.live()
        self.web.post_answer = requests.Timeout("synthetic")
        self._tick(self.start)
        row = self._row()
        self.assertEqual(
            (row.announcement_state, row.announcement_error), ("ambiguous", "transport_failed")
        )
        self.assertEqual(row.announcement_attempts, 1)
        # Too early to read back: nothing happens before the retry minute.
        self._tick(self.start + timedelta(seconds=20))
        self.assertEqual(len(self.web.requests), 3)
        self._tick(self.start + timedelta(minutes=1))
        row = self._row()
        self.assertEqual(row.announcement_state, "sent")
        self.assertEqual(row.announcement_receipt, f"{CHANNEL}:{TS}")
        self.assertEqual(len(self.web.posts), 1)
        read = self.web.requests[-1][1]["data"]
        self.assertEqual((read["channel"], read["limit"]), (CHANNEL, 200))
        self.assertAlmostEqual(float(read["oldest"]), self.start.timestamp() - 5)

    def test_absent_read_back_allows_one_more_attempt(self) -> None:
        self._prepared()
        self.observation.live()
        self.web.post_answer = Response(503, {"ok": False, "error": "fatal_error"})
        self._tick(self.start)
        row = self._row()
        self.assertEqual(
            (row.announcement_state, row.announcement_error), ("ambiguous", "http_503")
        )
        self.web.post_answer = None
        self._tick(self.start + timedelta(minutes=1))
        row = self._row()
        self.assertEqual(row.announcement_state, "sent")
        # Two attempts reached Slack; only the second one was posted.
        self.assertEqual(
            (row.announcement_attempts, len(self.web.posts), len(self.web.sent)), (2, 2, 1)
        )

    def test_unconfirmed_receipts_stop_after_the_last_attempt(self) -> None:
        self._prepared()
        self.observation.live()
        self.web.post_answer = requests.Timeout("synthetic")
        self._tick(self.start)
        for minute in range(1, 4):
            # None of the attempts ever reached the channel.
            self.web.history = []
            self._tick(self.start + timedelta(minutes=minute))
        row = self._row()
        self.assertEqual(
            (row.announcement_state, row.announcement_error), ("failed", "receipt_unconfirmed")
        )
        self.assertEqual((row.announcement_attempts, len(self.web.posts)), (3, 3))
        self.alert.assert_called_once()

    def test_an_incomplete_read_back_never_counts_as_absent(self) -> None:
        self._prepared()
        self.observation.live()
        self.web.post_answer = requests.Timeout("synthetic")
        self._tick(self.start)
        # The page that should confirm it is cut short: that is not an absence.
        self.web.history = []
        self.web.has_more = True
        self._tick(self.start + timedelta(minutes=1))
        self._tick(self.start + timedelta(minutes=2))
        row = self._row()
        self.assertEqual(row.announcement_state, "ambiguous")
        self.assertEqual((row.announcement_attempts, len(self.web.posts)), (1, 1))

    def test_a_rejection_fails_at_once_and_alerts(self) -> None:
        self._prepared()
        self.observation.live()
        self.web.post_answer = {"body": {"ok": False, "error": "channel_not_found"}}
        self._tick(self.start)
        row = self._row()
        self.assertEqual(
            (row.announcement_state, row.announcement_error), ("failed", "channel_not_found")
        )
        self.assertEqual(len(self.web.posts), 1)
        self.alert.assert_called_once()
        self._tick(self.start + timedelta(minutes=1))
        self.assertEqual(len(self.web.posts), 1)

    def test_rate_limit_waits_for_slack_before_reading_back(self) -> None:
        self._prepared()
        self.observation.live()
        self.web.post_answer = {
            "status": 429,
            "body": {"ok": False},
            "headers": {"Retry-After": "7"},
        }
        self._tick(self.start)
        self.assertEqual(self._row().announcement_state, "ambiguous")
        self.web.post_answer = None
        self._tick(self.start + timedelta(seconds=6))
        self.assertEqual(len(self.web.requests), 3)
        self._tick(self.start + timedelta(seconds=8))
        row = self._row()
        self.assertEqual((row.announcement_state, row.announcement_attempts), ("sent", 2))

    def test_a_bot_from_another_workspace_never_posts(self) -> None:
        self._prepared()
        self.observation.live()
        self.web.team_id = "T0OTHERWRK"
        self._tick(self.start)
        row = self._row()
        self.assertEqual(
            (row.announcement_state, row.announcement_error), ("", "access_unexpected_workspace")
        )
        self.assertEqual(self.web.posts, [])
        self.alert.assert_called_once()
        self.web.team_id = "T01TEAM001"
        self._tick(self.start + timedelta(minutes=1))
        self.assertEqual(self._row().announcement_state, "sent")

    def test_missing_slack_access_keeps_the_row_watching_until_it_is_granted(self) -> None:
        self._prepared()
        self.observation.live()
        self.web.token_status = 403
        self._tick(self.start)
        row = self._row()
        self.assertEqual(
            (row.announcement_state, row.announcement_error), ("", "access_mint_forbidden")
        )
        self.assertEqual(self.web.posts, [])
        self.alert.assert_called_once()
        # A second blocked minute reuses the same day period, so ops hears once.
        self._tick(self.start + timedelta(minutes=1))
        periods = {call.kwargs["period"] for call in self.alert.call_args_list}
        self.assertEqual(len(periods), 1)
        self.assertEqual(self.web.posts, [])
        # The grant arrives: the next tick claims and posts, nothing was lost.
        self.web.token_status = 200
        self._tick(self.start + timedelta(minutes=2))
        row = self._row()
        self.assertEqual((row.announcement_state, row.announcement_error), ("sent", ""))
        self.assertEqual(len(self.web.posts), 1)
        mints = [call for call in self.web.requests if call[0].endswith("/api/agent/token")]
        self.assertEqual(len(mints), 3)

    def test_missing_slack_access_expires_after_the_grace(self) -> None:
        self._prepared()
        self.web.token_status = 403
        for minute in range(-5, 6):
            self._tick(self.start + timedelta(minutes=minute))
        row = self._row()
        self.assertEqual(
            (row.announcement_state, row.announcement_error), ("", "access_mint_forbidden")
        )
        self._tick(self.start + timedelta(minutes=6))
        row = self._row()
        self.assertEqual((row.announcement_state, row.announcement_error), ("expired", ""))
        # The grant arriving now is too late: nothing is posted.
        self.web.token_status = 200
        self._tick(self.start + timedelta(minutes=7))
        self.assertEqual(self.web.posts, [])

    def test_an_unreachable_token_route_is_retried_not_claimed(self) -> None:
        self._prepared()
        self.observation.live()
        with patch.object(
            slack.requests, "post", side_effect=requests.ConnectionError("synthetic")
        ):
            self._tick(self.start)
        row = self._row()
        self.assertEqual((row.announcement_state, row.announcement_error), ("", "mint_unreachable"))
        self.assertEqual(self.web.posts, [])

    def test_overlapping_starts_each_post_once_in_start_order(self) -> None:
        earlier = make_event("Earlier event", days=2)
        self._schedule(earlier, self.start - timedelta(minutes=3))
        self._prepared(earlier)
        self._prepared()
        counts = self._tick(self.start - timedelta(minutes=4))
        self.assertEqual(counts["claimed"], 2)
        self.assertEqual(
            [post["text"] for post in self.web.posts],
            [
                self._text("Starting in 1 minute on our YouTube channel!", "Earlier event"),
                self._text("Starting in 4 minutes on our YouTube channel!"),
            ],
        )
        states = {self._row(earlier).announcement_state, self._row().announcement_state}
        self.assertEqual(states, {"sent"})

    def test_tick_posts_are_bounded_and_the_rest_follow_next_tick(self) -> None:
        rows = [self._prepared()]
        for index in range(announce.MAX_POSTS_PER_TICK):
            event = make_event(f"Overlap {index}", days=2)
            self._schedule(event, self.start + timedelta(minutes=index + 1))
            rows.append(self._prepared(event))
        self._tick(self.start + timedelta(minutes=1))
        self.assertEqual(len(self.web.posts), announce.MAX_POSTS_PER_TICK)
        self._tick(self.start + timedelta(minutes=2))
        self.assertEqual(len(self.web.posts), len(rows))
        self.assertTrue(all(self._row(r.event).announcement_state == "sent" for r in rows))

    def test_a_check_outage_is_retried_and_a_missing_broadcast_is_closed(self) -> None:
        self._prepared()
        self.observation.live()
        with patch.object(
            dapier, "call", side_effect=dapier.DapierError("dapier_unreachable", "x")
        ):
            self._tick(self.start)
        self.assertEqual(self._row().announcement_error, "check_dapier_unreachable")
        with patch.object(dapier, "call", side_effect=dapier.DapierError("not_found", "x")):
            self._tick(self.start + timedelta(minutes=1))
        self.assertEqual(
            (self._row().announcement_state, self._row().announcement_error),
            ("skipped", "not_found"),
        )

    # --- wiring -------------------------------------------------------------

    def test_the_minute_tick_runs_the_announcement(self) -> None:
        with patch.object(announce, "reconcile_due", return_value={}) as watcher:
            jobs.run_reconcile(None, {})
        watcher.assert_called_once_with()

    def test_inventory_is_read_only(self) -> None:
        self._prepared()
        self.observation.live()
        out = StringIO()
        with override_settings(ENVIRONMENT="production"):
            call_command("livestream_announcements", "inventory", "--hours", "2", stdout=out)
        report = json.loads(out.getvalue())
        self.assertEqual(
            (report["environment"], report["enabled"], report["channel"]),
            ("production", True, CHANNEL),
        )
        entry = report["rows"][0]
        self.assertEqual(
            (entry["eligible"], entry["reason"], entry["state"]), (True, "eligible", None)
        )
        self.assertEqual(
            entry["window"],
            [
                (self.start - announce.ANNOUNCE_LEAD).isoformat(),
                (self.start + announce.LATE_GRACE).isoformat(),
            ],
        )
        self.assertNotIn("observed_at", entry)
        self.assertNotIn("live_at", entry)
        self.assertEqual(self.observation.calls, [])

    def test_access_check_reports_the_bot_without_its_token(self) -> None:
        report = slack.access_check(CHANNEL)
        self.assertEqual((report["id"], report["is_member"]), (CHANNEL, True))
        self.assertNotIn("xoxb-synthetic-bot-token", json.dumps(report))

    def test_receipt_must_echo_the_exact_channel(self) -> None:
        self._prepared()
        self.observation.live()
        identity = {"ok": True, **BOT.__dict__, "bot_id": BOT.bot_id}
        other_channel = {"ok": True, "channel": "C0OTHER0001", "ts": TS}
        with patch.object(
            slack,
            "_call",
            side_effect=lambda _t, m, **_: identity if m == "auth.test" else other_channel,
        ):
            self._tick(self.start)
        self.assertEqual(
            (self._row().announcement_state, self._row().announcement_error),
            ("ambiguous", "receipt_missing"),
        )
