from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase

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

    def fake_dapier(self, operation, payload, **kwargs):
        self.assertIn(operation, {"recovery-check", "recover", "finish"})
        self.assertEqual(payload["broadcast_id"], self.row.broadcast_id)
        self.assertEqual(payload["stream_id"], self.row.stream_id)
        self.assertEqual(payload["zoom_meeting_id"], self.row.zoom_meeting_id)
        self.ops.append(operation)
        if operation == "finish":
            return {"finished": True, "life_cycle_status": "complete"}
        return self.observation

    @patch("event_livestream.recovery.queue_ops_alert")
    @patch("event_livestream.dapier.call")
    def test_worker_leaves_in_progress_rows_and_pending_finishes_alone(self, provider, alert):
        for state in ("prepared", "starting", "live", "sent"):
            with self.subTest(state=state):
                self.row.state = state
                self.row.finish_requested_at = self.start
                self.row.recovery_retry_at = self.start
                self.row.save()
                for minutes in (-1, 0, 2, 60):
                    with self.captureOnCommitCallbacks(execute=True):
                        reconcile_due(self.start + timedelta(minutes=minutes))
                self.row.refresh_from_db()
                self.assertEqual(self.row.state, state)
                self.assertIsNone(self.row.finish_confirmed_at)
                self.assertEqual(self.row.recovery_attempts, 0)
        provider.assert_not_called()
        alert.assert_not_called()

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
