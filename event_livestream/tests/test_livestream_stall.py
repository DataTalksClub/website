"""The per-minute livestream reconcile has a stall signal and a safe recovery.

On 2026-12-14 the worker produced no reconcile jobs from 10:45 through 11:01
CET, so the T-10 notice for a prepared event went out late.  The reconcile is
clock-based and idempotent -- a late tick still sends exactly one notice per
prepared link -- and the stall check below pages the ops channel on its own
schedule while due rows exist but no reconcile has succeeded recently.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta
from io import StringIO
from typing import Any
from unittest.mock import patch

from community_base.events.models import Event
from community_base.jobs.models import JobIntent
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from event_livestream import dapier
from event_livestream.dapier import DapierError
from event_livestream.health import (
    STALL_CHECK_HANDLER,
    STALL_CHECK_SCHEDULE,
    check_and_alert,
    stall_problems,
)
from event_livestream.jobs import RECONCILE_HANDLER, RECONCILE_SCHEDULE
from event_livestream.models import EventLivestream
from event_livestream.services import configure_livestream, reconcile_due
from events.launch_mail import HANDLER
from events.tests.cohort_fixtures import make_event

ZOOM = "81234567890"
WATCH = "https://www.youtube.com/watch?v=abcDeFG1234"
STUDIO = "https://studio.youtube.com/video/abcDeFG1234/livestreaming"
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic-poster"
SETTINGS = {
    "EVENT_LIVESTREAM_DAPIER_URL": "https://dapier.example.invalid",
    "EVENT_LIVESTREAM_DAPIER_TOKEN": "x" * 40,
}


class FakeDapier:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.meeting_started = False
        self.youtube_live = False
        self.fail: dict[str, DapierError] = {}

    def __call__(self, op: str, payload: dict[str, Any], **_: Any) -> dict[str, Any]:
        if op == "thumbnail":
            if "thumbnail" in self.fail:
                raise self.fail["thumbnail"]
            return {"thumbnail_set": True}
        self.calls.append((op, payload))
        if op in self.fail:
            raise self.fail[op]
        if op == "prepare":
            return {
                "broadcast_id": "abcDeFG1234",
                "stream_id": "stream-1",
                "watch_url": WATCH,
                "studio_url": STUDIO,
                "zoom_livestream_configured": True,
                "managed_recovery": payload.get("managed_recovery", False),
            }
        if op == "delete":
            return {}
        if op == "start":
            if not self.meeting_started:
                raise DapierError("meeting_not_started", "The host has not started the meeting.")
            return {"status": "started"}
        if op == "check":
            return {"life_cycle_status": "live" if self.youtube_live else "ready"}
        return {}


def _succeeded_reconcile(at: datetime) -> JobIntent:
    job = JobIntent.objects.create(
        handler=RECONCILE_HANDLER,
        key_hash=f"stall-test-{uuid.uuid4().hex}",
        payload={},
        payload_hash="h",
        status=JobIntent.Status.SUCCEEDED,
        available_at=at,
    )
    JobIntent.objects.filter(pk=job.pk).update(updated_at=at)
    return job


@override_settings(**SETTINGS)
class LivestreamStallTests(TestCase):
    def setUp(self) -> None:
        self.fake = FakeDapier()
        patcher = patch.object(dapier, "call", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        poster = patch(
            "event_livestream.services._poster",
            side_effect=lambda event: (PNG, hashlib.sha256(PNG).hexdigest()),
        )
        poster.start()
        self.addCleanup(poster.stop)

    def _window(self, *, minutes_to_start: int = 30) -> tuple[datetime, Event]:
        now = timezone.now()
        event = make_event("Synthetic stall event", days=7)
        start = now + timedelta(minutes=minutes_to_start)
        event.start_datetime = start
        event.end_datetime = start + timedelta(hours=1)
        event.save(update_fields=("start_datetime", "end_datetime"))
        configure_livestream(
            {"mode": "auto", "zoom_meeting_id": ZOOM, "source_ref": "dataops:card:stall"},
            event_id=event.content_id,
        )
        return now, event

    def test_quiet_when_nothing_due(self) -> None:
        self.assertEqual(stall_problems(timezone.now()), {})

    def test_quiet_when_ticks_fresh(self) -> None:
        now, _event = self._window()
        _succeeded_reconcile(now - timedelta(minutes=1))
        self.assertEqual(stall_problems(now), {})

    def test_quiet_after_success_supersedes_a_historical_failure(self) -> None:
        now, _event = self._window()
        failed_at = now - timedelta(hours=2)
        failed = JobIntent.objects.create(
            handler=RECONCILE_HANDLER,
            key_hash=f"stall-failed-{uuid.uuid4().hex}",
            payload={},
            payload_hash="h",
            status=JobIntent.Status.FAILED,
            available_at=failed_at,
        )
        JobIntent.objects.filter(pk=failed.pk).update(created_at=failed_at, updated_at=failed_at)
        _succeeded_reconcile(now - timedelta(minutes=1))
        with patch("accounts.services.newsletter_sync_health.send_ops_alert") as alert:
            self.assertEqual(check_and_alert(now), {})
            alert.assert_not_called()

    def test_alerts_when_ticks_stalled_with_due_rows(self) -> None:
        now, _event = self._window()
        _succeeded_reconcile(now - timedelta(minutes=10))
        problems = stall_problems(now)
        self.assertGreaterEqual(problems["due_rows"], 1)
        self.assertGreaterEqual(problems["stalled_minutes"], 10)
        with patch("accounts.services.newsletter_sync_health.send_ops_alert") as alert:
            self.assertEqual(check_and_alert(now), problems)
            alert.assert_called_once()
            self.assertEqual(alert.call_args.args[0], "livestream_reconcile_stalled")

    def test_alerts_when_no_reconcile_has_ever_succeeded(self) -> None:
        now, _event = self._window()
        self.assertIn("due_rows", stall_problems(now))

    def test_stuck_reconcile_jobs_are_reported(self) -> None:
        now, _event = self._window()
        _succeeded_reconcile(now - timedelta(minutes=1))
        JobIntent.objects.create(
            handler=RECONCILE_HANDLER,
            key_hash=f"stall-stuck-{uuid.uuid4().hex}",
            payload={},
            payload_hash="h",
            status=JobIntent.Status.PENDING,
            available_at=now - timedelta(minutes=10),
        )
        JobIntent.objects.filter(handler=RECONCILE_HANDLER).exclude(
            status=JobIntent.Status.SUCCEEDED
        ).update(created_at=now - timedelta(minutes=10))
        self.assertEqual(stall_problems(now)["stuck_jobs"], 1)

    def test_recovery_tick_after_gap_sends_single_notice_with_link(self) -> None:
        """The 2026-12-14 shape: prepared early, no ticks across T-10, one late notice."""

        _now, event = self._window(minutes_to_start=70)
        start = event.start_datetime
        reconcile_due(start - timedelta(minutes=59))  # prepare at T-59, link ready
        row = EventLivestream.objects.get(event=event)
        self.assertEqual(row.state, "prepared")
        self.assertTrue(row.watch_url)
        # The prepared link exists but T-10 has not come: nothing is emailed.
        reconcile_due(start - timedelta(minutes=11))
        self.assertEqual(JobIntent.objects.filter(handler=HANDLER).count(), 0)
        # No ticks from 10:45 through 11:01; the first recovery tick sends once.
        reconcile_due(start - timedelta(minutes=9))
        self.assertEqual(JobIntent.objects.filter(handler=HANDLER).count(), 1)
        event.refresh_from_db()
        self.assertEqual(event.location, WATCH)
        # The next tick never queues it again.
        reconcile_due(start - timedelta(minutes=8))
        self.assertEqual(JobIntent.objects.filter(handler=HANDLER).count(), 1)

    def test_recovery_tick_sends_nothing_without_a_prepared_link(self) -> None:
        """Only send ten minutes before if we have the prepared stream link."""

        _now, event = self._window(minutes_to_start=70)
        start = event.start_datetime
        self.fake.fail["prepare"] = DapierError("dapier_error", "YouTube is slow.")
        reconcile_due(start - timedelta(minutes=59))
        reconcile_due(start - timedelta(minutes=30))
        reconcile_due(start - timedelta(minutes=9))
        self.assertEqual(JobIntent.objects.filter(handler=HANDLER).count(), 0)
        row = EventLivestream.objects.get(event=event)
        self.assertEqual(row.published_ref, "")

    def test_reconcile_command_advances_due_rows(self) -> None:
        _now, event = self._window(minutes_to_start=30)
        out = StringIO()
        call_command("reconcile_livestream", stdout=out)
        self.assertIn("reconciled: 1", out.getvalue())
        self.assertEqual(EventLivestream.objects.get(event=event).state, "prepared")

    def test_stall_check_is_its_own_worker_schedule(self) -> None:
        from community_base.jobs.registry import registered_schedules

        from core.tests import test_bootstrap_context

        self.assertEqual(RECONCILE_SCHEDULE, "events.livestream-reconcile")
        definition = next(d for d in registered_schedules() if d.name == STALL_CHECK_SCHEDULE)
        self.assertEqual(definition.handler, STALL_CHECK_HANDLER)
        self.assertEqual(definition.cron, "*/5 * * * *")
        result = test_bootstrap_context.BootstrapParserTests().import_deployed_settings(
            "production",
            command=(
                "from website.settings import worker; "
                f"assert {RECONCILE_SCHEDULE!r} in worker.WORKER_LOCAL_SCHEDULES; "
                f"assert {STALL_CHECK_SCHEDULE!r} in worker.WORKER_LOCAL_SCHEDULES"
            ),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
