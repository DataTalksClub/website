import json
from datetime import timedelta
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from event_livestream.dapier import DapierError
from event_livestream.models import LivestreamRehearsal
from event_livestream.rehearsals import reconcile_due

State = LivestreamRehearsal.State


class RehearsalRetryTests(TestCase):
    def setUp(self) -> None:
        self.now = timezone.now()
        scheduled = self.now - timedelta(days=1)
        self.row = LivestreamRehearsal.objects.create(
            idempotency_key="test-retry",
            title="Isolated test",
            scheduled_start=scheduled,
            zoom_meeting_id="123456789",
            zoom_meeting_created=True,
            state=State.FINISHED,
            broadcast_id="original",
            stream_id="original-stream",
            watch_url="https://www.youtube.com/watch?v=original",
            studio_url="https://studio.youtube.com/video/original/livestreaming",
            provider_ready=True,
            provider_privacy="unlisted",
            zoom_livestream_configured=True,
            prepared_at=scheduled - timedelta(minutes=59),
            prepared_for_start=scheduled,
            finished_at=scheduled + timedelta(hours=1),
            last_error_code="meeting_not_started",
            thumbnail_broadcast_id="original",
            thumbnail_sha256="a" * 64,
            thumbnail_set_at=scheduled - timedelta(minutes=58),
        )
        self.readback = {
            "zoom_meeting_id": self.row.zoom_meeting_id,
            "broadcast_id": self.row.broadcast_id,
            "stream_id": self.row.stream_id,
            "watch_url": self.row.watch_url,
            "life_cycle_status": "ready",
            "meeting_status": "waiting",
            "privacy": "unlisted",
            "started": False,
        }
        self.original_finished_at = self.row.finished_at
        self.identity = self._identity()

    def _identity(self) -> tuple:
        self.row.refresh_from_db()
        return (
            self.row.pk,
            self.row.zoom_meeting_id,
            self.row.broadcast_id,
            self.row.stream_id,
            self.row.watch_url,
            self.row.studio_url,
            self.row.provider_privacy,
            self.row.thumbnail_broadcast_id,
            self.row.thumbnail_sha256,
            self.row.thumbnail_set_at,
            self.row.scheduled_start,
            self.row.prepared_at,
            self.row.prepared_for_start,
        )

    def _cli(self, *args, rehearsal_id=None) -> dict:
        out = StringIO()
        with patch("event_livestream.rehearsal_retry.timezone.now", return_value=self.now):
            call_command(
                "livestream_rehearsal_retry",
                str(rehearsal_id or self.row.pk),
                *args,
                stdout=out,
            )
        return json.loads(out.getvalue())

    @patch("event_livestream.dapier.call")
    def test_open_only_reads_then_original_worker_starts_when_host_is_ready(self, call) -> None:
        call.return_value = self.readback
        self.assertIsNone(self._cli()["rehearsal"]["retry_until"])
        self.assertEqual(self._cli("--open")["rehearsal"]["state"], State.PREPARED)
        self.assertEqual(self._identity(), self.identity)
        deadline = self.now + timedelta(minutes=15)
        self.assertEqual(self.row.retry_until, deadline)
        self.assertEqual(self.row.original_finished_at, self.original_finished_at)
        self.assertEqual([item.args[0] for item in call.call_args_list], ["retry-check"] * 2)

        with self.assertRaises(CommandError):
            self._cli("--open")
        call.reset_mock()
        call.side_effect = DapierError("meeting_not_started", "Waiting for host")
        reconcile_due(self.now + timedelta(minutes=1))
        self.row.refresh_from_db()
        self.assertEqual(self.row.state, State.PREPARED)
        self.assertIsNone(self.row.started_at)
        call.assert_called_once_with(
            "retry-start",
            {
                "event_ref": f"dtc-rehearsal-{self.row.pk}",
                "zoom_meeting_id": self.row.zoom_meeting_id,
                "broadcast_id": self.row.broadcast_id,
                "stream_id": self.row.stream_id,
                "start_before": deadline.isoformat(),
            },
        )

        call.reset_mock()
        call.side_effect = [
            {"started": True},
            {"life_cycle_status": "live", "privacy": "unlisted"},
            {"life_cycle_status": "complete", "privacy": "unlisted"},
        ]
        reconcile_due(self.now + timedelta(minutes=2))
        reconcile_due(deadline)
        self.assertEqual(self._identity(), self.identity)
        self.assertEqual(self.row.state, State.FINISHED)
        self.assertEqual(self.row.finished_at, deadline)
        self.assertEqual(self.row.started_at, self.now + timedelta(minutes=2))
        self.assertEqual(self.row.live_at, self.row.started_at)
        self.assertEqual(
            [item.args[0] for item in call.call_args_list], ["retry-start", "check", "check"]
        )
        with self.assertRaises(CommandError):
            self._cli("--open")

    @patch("event_livestream.dapier.call")
    def test_expired_retry_cannot_start_or_reopen(self, call) -> None:
        call.return_value = self.readback
        self._cli("--open")
        self.row.refresh_from_db()
        call.reset_mock()
        call.return_value = {"life_cycle_status": "ready", "privacy": "unlisted"}
        reconcile_due(self.row.retry_until)
        self.assertEqual(self._identity(), self.identity)
        self.assertEqual(self.row.state, State.FINISHED)
        self.assertIsNone(self.row.started_at)
        self.assertIsNone(self.row.live_at)
        with self.assertRaises(CommandError):
            self._cli("--open")
        self.assertEqual([item.args[0] for item in call.call_args_list], ["check"])

    @patch("event_livestream.dapier.call")
    def test_refuses_unknown_and_started_rehearsals_before_provider_access(self, call) -> None:
        with self.assertRaises(CommandError):
            self._cli("--open", rehearsal_id=uuid4())
        self.row.started_at = self.row.scheduled_start
        self.row.save(update_fields=["started_at"])
        with self.assertRaises(CommandError):
            self._cli("--open")
        call.assert_not_called()

    @patch("event_livestream.dapier.call")
    def test_refuses_public_replayed_or_rebound_readback_without_opening(self, call) -> None:
        for field, value in (
            ("privacy", "public"),
            ("life_cycle_status", "complete"),
            ("zoom_meeting_id", "987654321"),
            ("stream_id", "different-stream"),
        ):
            with self.subTest(field=field):
                call.return_value = {**self.readback, field: value}
                with self.assertRaises(CommandError):
                    self._cli("--open")
                self.row.refresh_from_db()
                self.assertIsNone(self.row.retry_until)
                self.assertEqual(self._identity(), self.identity)
