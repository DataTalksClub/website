"""Live-start Slack announcement: observation window, filters, template and idempotent delivery.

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
from community_base.events.models import Event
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
                self.history.insert(0, {"user": BOT.user_id, "text": data["text"], "ts": TS})
                raise answer
            if isinstance(answer, Response):
                # Slack answered: the message was not posted.
                return answer
            if isinstance(answer, dict):
                return Response(answer.get("status", 200), answer["body"], answer.get("headers"))
            self.sent.append(data)
            self.history.insert(0, {"user": BOT.user_id, "text": data["text"], "ts": TS})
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
            "actual_start_time": "2026-12-15T18:00:05.000+00:00",
            **self.answer,
        }

    def live(self, **extra: Any) -> None:
        self.answer = {
            "life_cycle_status": "live",
            "stream_status": "active",
            "health_status": "good",
            **extra,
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

    # --- copy ---------------------------------------------------------------

    def test_post_is_the_sop_template_with_the_prepared_watch_link(self) -> None:
        text = announce.announcement_text(self.event, WATCH)
        local = self.start.astimezone(announce._zone(self.event))
        expected = "\n\n".join(
            [
                'Join us for the "Practical Data Workflows" Event!',
                "Speaker: Synthetic Speaker",
                f"Date: {local:%A}, {local:%B} {local.day}, {local.year}",
                f"Time: {local:%H:%M} {local:%Z}",
                "This event focuses on Putting AI to work on real data.",
                f"Register here: {announce.event_page_url(self.event)}",
                f"Watch live: {WATCH}",
            ]
        )
        self.assertEqual(text, expected)
        self.assertRegex(
            expected.split("\n\n")[2], r"^Date: [A-Z][a-z]+, [A-Z][a-z]+ \d{1,2}, \d{4}$"
        )
        self.assertRegex(expected.split("\n\n")[3], r"^Time: \d{2}:\d{2} (CET|CEST)$")

    def test_blocks_without_a_value_are_left_out_and_markup_is_escaped(self) -> None:
        event = make_event("R&D <Talk>")
        text = announce.announcement_text(event, WATCH)
        self.assertIn('Join us for the "R&amp;D &lt;Talk&gt;" Event!', text)
        # A stored event always has a speaker or a description (the database
        # enforces it), so the empty case is an unsaved row.
        bare = Event(title="Bare", slug="bare", start_datetime=self.start, description="")
        register = "https://datatalks.club/events/1/bare"
        with (
            patch.object(announce, "speaker_names", return_value=[]),
            patch.object(announce, "event_page_url", return_value=register),
        ):
            text = announce.announcement_text(bare, WATCH)
        self.assertNotIn("Speaker:", text)
        self.assertNotIn("This event focuses on", text)
        self.assertTrue(text.endswith(f"Register here: {register}\n\nWatch live: {WATCH}"))

    def test_summary_keeps_the_first_sentence_and_truncates_long_copy(self) -> None:
        self.assertEqual(announce.summary("**Bold** _it_ `code` text. Next."), "Bold it code text.")
        self.assertEqual(announce.summary("<p>One &amp; only</p>"), "One &amp; only")
        long = "word " * 80
        self.assertLessEqual(len(announce.summary(long)), 200)
        self.assertTrue(announce.summary(long).endswith("word"))

    # --- observation --------------------------------------------------------

    def test_posts_once_when_the_exact_prepared_broadcast_goes_live(self) -> None:
        self._prepared()
        self._tick(self.start - timedelta(minutes=11))
        self.observation.live()
        self._tick(self.start - timedelta(minutes=1))
        row = self._row()
        self.assertEqual(row.announcement_state, "sent")
        self.assertEqual(row.announcement_receipt, f"{CHANNEL}:{TS}")
        self.assertEqual(row.live_observed_at, self.start - timedelta(minutes=1))
        # The T-10 notice reconcile reads ``live_at`` as its stop signal.
        self.assertIsNone(row.live_at)
        self.assertEqual(
            self.observation.calls, [{"broadcast_id": WATCH_ID, "stream_id": "stream-1"}]
        )
        post = self.web.posts[0]
        self.assertEqual(post["channel"], CHANNEL)
        self.assertEqual((post["unfurl_links"], post["unfurl_media"]), ("true", "true"))
        self.assertIn(f"Register here: {announce.event_page_url(self.event)}", post["text"])
        self.assertIn(f"Watch live: {WATCH}", post["text"])
        # A reconnect, a second worker or a later tick never posts again.
        self._tick(self.start + timedelta(minutes=1))
        self._tick(self.start + timedelta(minutes=2))
        self.assertEqual(len(self.web.posts), 1)
        self.assertEqual(len(self.observation.calls), 1)
        mint = self.web.requests[0][1]["json"]
        self.assertEqual(mint, {"connection_id": "slack", "agent": "dtc-website-livestream"})

    def test_live_needs_an_active_feed(self) -> None:
        self._prepared()
        self.observation.live(stream_status="inactive", health_status="noData")
        self._tick(self.start)
        self.observation.live()
        self._tick(self.start + timedelta(minutes=1))
        row = self._row()
        self.assertEqual(row.announcement_state, "sent")
        self.assertEqual(row.live_observed_at, self.start + timedelta(minutes=1))
        # The T-10 notice reconcile reads ``live_at`` as its stop signal.
        self.assertIsNone(row.live_at)

    def test_delayed_start_is_announced_until_the_event_ends(self) -> None:
        self._prepared()
        self._tick(self.start + timedelta(minutes=39))
        self.observation.live()
        self._tick(self.start + timedelta(minutes=40))
        self.assertEqual(self._row().announcement_state, "sent")

    def test_nothing_is_observed_before_the_window(self) -> None:
        self._prepared()
        self._tick(self.start - timedelta(minutes=30))
        self.observation.live()
        self.assertEqual(self._run(self.start - timedelta(minutes=11)), {"rows": 0, "claimed": 0})
        self.assertEqual(self.observation.calls, [])

    def test_finished_unseen_and_expired_rows_are_never_caught_up(self) -> None:
        self._prepared()
        self.observation.answer = {"life_cycle_status": "complete"}
        self._tick(self.start + timedelta(minutes=5))
        row = self._row()
        self.assertEqual(
            (row.announcement_state, row.announcement_error), ("skipped", "completed_unseen")
        )
        self.assertIsNone(row.live_at)
        self.assertEqual(self.web.requests, [])
        later = make_event("Long over", days=3)
        self._schedule(later, self.now - timedelta(hours=3))
        self._prepared(later)
        self.observation.live()
        self._run(self.now)
        self.assertEqual(self._row(later).announcement_state, "expired")
        self._tick(self.now - timedelta(days=1))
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
        # An unlisted or manual row is never looked at; an observable but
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
        # Outside production nothing is observed.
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
        self.assertIsNotNone(row.live_observed_at)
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
        self._schedule(earlier, self.start - timedelta(minutes=30))
        self._prepared(earlier)
        self._prepared()
        self.observation.live(actual_start_time="2026-12-15T17:30:10.000+00:00")
        counts = self._tick(self.start)
        self.assertEqual(counts["claimed"], 2)
        titles = [post["text"].splitlines()[0] for post in self.web.posts]
        self.assertEqual(
            titles,
            [
                'Join us for the "Earlier event" Event!',
                'Join us for the "Practical Data Workflows" Event!',
            ],
        )
        self.assertEqual(self._row(earlier).live_observed_at, self.start)

    def test_tick_posts_are_bounded_and_the_rest_follow_next_tick(self) -> None:
        rows = [self._prepared()]
        for index in range(announce.MAX_POSTS_PER_TICK):
            event = make_event(f"Overlap {index}", days=2)
            self._schedule(event, self.start + timedelta(minutes=index + 1))
            rows.append(self._prepared(event))
        self.observation.live()
        self._tick(self.start)
        self.assertEqual(len(self.web.posts), announce.MAX_POSTS_PER_TICK)
        self._tick(self.start + timedelta(minutes=1))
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
