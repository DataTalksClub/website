from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from event_livestream.dapier import DapierError
from event_livestream.models import EventLivestream, LivestreamRehearsal
from event_livestream.rehearsals import finish_rehearsal, rehearsal_ref
from event_livestream.rehearsals import reconcile_due as reconcile_rehearsals
from event_livestream.services import reconcile_due
from events.tests.cohort_fixtures import make_event

LIVE = {"life_cycle_status": "live", "meeting_status": "started"}
MISSING = {**LIVE, "stream_status": "inactive", "health_status": "noData"}
HEALTHY = {**LIVE, "stream_status": "active", "health_status": "good"}


class LivestreamRecoveryTests(TestCase):
    def setUp(self):
        self.event = make_event("Synthetic recovery event", days=1)
        self.start = self.event.start_datetime
        self.row = EventLivestream.objects.create(
            event=self.event,
            mode="auto",
            state="sent",
            broadcast_id="original-video",
            stream_id="original-stream",
            zoom_meeting_id="123456789",
            watch_url="https://www.youtube.com/watch?v=original-video",
            managed_recovery=True,
            live_at=self.start,
            sent_at=self.start,
        )
        self.ops = []
        self.observation = HEALTHY
        self.restart_error = None

    def fake_dapier(self, operation, payload, **kwargs):
        self.assertIn(operation, {"recovery-check", "recover", "finish"})
        self.assertEqual(payload["broadcast_id"], self.row.broadcast_id)
        self.assertEqual(payload["stream_id"], self.row.stream_id)
        self.assertEqual(payload["zoom_meeting_id"], self.row.zoom_meeting_id)
        self.ops.append(operation)
        if operation == "recover" and self.restart_error:
            raise self.restart_error
        if operation == "finish":
            return {"finished": True, "life_cycle_status": "complete"}
        return self.observation

    def tick(self, seconds):
        with self.captureOnCommitCallbacks(execute=True):
            reconcile_due(self.start + timedelta(seconds=seconds))
        self.row.refresh_from_db()

    @patch("event_livestream.recovery.queue_ops_alert")
    def test_sustained_outage_alerts_after_one_minute_and_same_feed_recovers(self, alert):
        with patch("event_livestream.dapier.call", side_effect=self.fake_dapier):
            self.tick(0)
            self.observation = MISSING
            self.tick(60)
            self.tick(119)
            self.assertIsNone(self.row.interruption_alerted_at)
            alert.assert_not_called()
            self.tick(120)
            self.assertEqual(
                (self.row.interruption_alerted_at - self.row.feed_missing_since).total_seconds(),
                60,
            )
            self.assertEqual(self.row.recovery_attempts, 1)
            alert.assert_called_once()
            self.assertIn(self.row.watch_url, alert.call_args.args[1]["alert_summary"])
            self.tick(121)
            self.tick(180)
            self.assertEqual(self.ops.count("recover"), 1)
            self.assertIsNone(self.row.ingest_restored_at)
            self.observation = HEALTHY
            self.tick(240)
        self.assertEqual(self.row.state, "sent")
        self.assertEqual(self.row.sent_at, self.start)
        self.assertIsNotNone(self.row.ingest_restored_at)
        self.assertIsNone(self.row.feed_missing_since)
        alert.assert_called_once()

    @patch("event_livestream.recovery.queue_ops_alert")
    def test_transient_loss_and_duplicate_ticks_do_not_alert_or_restart(self, alert):
        with patch("event_livestream.dapier.call", side_effect=self.fake_dapier):
            self.observation = MISSING
            self.tick(0)
            self.observation = HEALTHY
            self.tick(30)
            self.observation = MISSING
            self.tick(60)
            self.tick(60)
            self.observation = HEALTHY
            self.tick(90)
        self.assertNotIn("recover", self.ops)
        alert.assert_not_called()

    @patch("event_livestream.recovery.queue_ops_alert")
    def test_restart_rejection_and_exhaustion_escalate_once(self, alert):
        for error, expected, attempts in (
            (DapierError("restart_rejected", "Zoom declined.", 409), "restart_rejected", 1),
            (None, "retries_exhausted", 3),
        ):
            with self.subTest(expected=expected):
                self.row.feed_missing_since = self.row.interruption_alerted_at = None
                self.row.recovery_retry_at = self.row.recovery_escalated_at = None
                self.row.recovery_stopped_reason = ""
                self.row.recovery_attempts = 0
                self.row.save()
                self.restart_error = error
                self.observation = MISSING
                self.ops.clear()
                alert.reset_mock()
                with patch("event_livestream.dapier.call", side_effect=self.fake_dapier):
                    for seconds in range(0, 541, 60):
                        self.tick(seconds)
                self.assertEqual(self.row.recovery_stopped_reason, expected)
                self.assertEqual(self.ops.count("recover"), attempts)
                self.assertEqual(alert.call_count, 2)

    @patch("event_livestream.recovery.queue_ops_alert")
    def test_inactive_meeting_and_completed_broadcast_escalate_without_restart(self, alert):
        with patch("event_livestream.dapier.call", side_effect=self.fake_dapier):
            self.observation = {**MISSING, "meeting_status": "waiting"}
            self.tick(0)
            self.tick(60)
            self.tick(120)
            self.assertEqual(self.row.recovery_stopped_reason, "meeting_inactive")
            alert.assert_called_once()
            self.observation = {"life_cycle_status": "complete"}
            self.tick(180)
            self.tick(240)
        self.assertEqual(self.row.state, "finished")
        self.assertEqual(self.row.recovery_stopped_reason, "broadcast_complete")
        self.assertNotIn("recover", self.ops)
        self.assertEqual(alert.call_count, 2)

    @patch("event_livestream.recovery.queue_ops_alert")
    def test_finish_intent_wins_over_pending_restart(self, alert):
        with patch("event_livestream.dapier.call", side_effect=self.fake_dapier):
            self.observation = MISSING
            self.tick(0)
            with self.captureOnCommitCallbacks(execute=True):
                reconcile_due(self.start + timedelta(seconds=60))
                call_command(
                    "livestream_recovery", "finish", str(self.event.content_id), stdout=StringIO()
                )
            self.tick(120)
            self.tick(240)
        self.assertEqual(self.ops, ["recovery-check", "recovery-check", "finish"])
        self.assertEqual(self.row.state, "finished")
        self.assertIsNotNone(self.row.finish_requested_at)
        self.assertIsNotNone(self.row.finish_confirmed_at)
        alert.assert_called_once()

    @patch("event_livestream.recovery.queue_ops_alert")
    def test_isolated_unlisted_rehearsal_recovers_and_finishes_without_mail(self, alert):
        row = LivestreamRehearsal.objects.create(
            idempotency_key="isolated-feed-loss",
            title="Isolated feed loss test",
            scheduled_start=self.start,
            state="live",
            broadcast_id=self.row.broadcast_id,
            stream_id=self.row.stream_id,
            zoom_meeting_id=self.row.zoom_meeting_id,
            watch_url=self.row.watch_url,
            provider_privacy="unlisted",
            managed_recovery=True,
            live_at=self.start,
        )
        self.assertEqual(row.privacy, "unlisted")
        with patch("event_livestream.dapier.call", side_effect=self.fake_dapier) as provider:
            self.observation = MISSING
            with self.captureOnCommitCallbacks(execute=True):
                reconcile_rehearsals(self.start)
                reconcile_rehearsals(self.start + timedelta(seconds=60))
            self.assertIn("recover", self.ops)
            row.refresh_from_db()
            self.assertIsNone(row.ingest_restored_at)
            self.observation = HEALTHY
            reconcile_rehearsals(self.start + timedelta(seconds=120))
            row.refresh_from_db()
            self.assertIsNotNone(row.ingest_restored_at)
            finish_rehearsal(rehearsal_id=row.pk)
            self.observation = MISSING
            reconcile_rehearsals(self.start + timedelta(seconds=180))
            reconcile_rehearsals(self.start + timedelta(seconds=240))
        row.refresh_from_db()
        self.assertEqual(row.state, "finished")
        self.assertEqual(row.watch_url, self.row.watch_url)
        self.assertIsNotNone(row.finish_confirmed_at)
        self.assertEqual(self.ops.count("recover"), 1)
        self.assertTrue(
            all(call.args[1]["event_ref"] == rehearsal_ref(row) for call in provider.call_args_list)
        )
        alert.assert_not_called()

    @patch("event_livestream.recovery.queue_ops_alert")
    def test_returning_host_can_recover_the_still_live_broadcast(self, alert):
        with patch("event_livestream.dapier.call", side_effect=self.fake_dapier):
            self.observation = {**MISSING, "meeting_status": "waiting"}
            self.tick(0)
            self.tick(60)
            self.assertNotIn("recover", self.ops)
            self.assertIsNone(self.row.finish_requested_at)
            self.observation = MISSING
            self.tick(120)
            self.assertEqual(self.ops.count("recover"), 1)
            self.observation = HEALTHY
            self.tick(180)
        self.assertIsNotNone(self.row.ingest_restored_at)
        alert.assert_called_once()
