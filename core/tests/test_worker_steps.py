"""A failing step of the worker loop leaves a record the dead-work notice counts."""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from community_base.jobs.models import JobIntent
from community_base.jobs.registry import registered_schedules
from django.db import OperationalError
from django.test import TestCase, override_settings

from core.management.commands.jobs_worker import Command as WorkerCommand
from core.worker_schedules import dispatch_due_schedules
from core.worker_steps import record_step_failure

HEALTH = "accounts.newsletter-sync-health"
DIGEST = "courses.registration-digest"
NOW = datetime(2026, 12, 7, 4, 31, tzinfo=UTC)


def _failure(message: str) -> RuntimeError:
    try:
        raise RuntimeError(message)
    except RuntimeError as error:
        return error


def _run_one_tick() -> None:
    command = WorkerCommand(stdout=io.StringIO(), stderr=io.StringIO())
    with (
        patch("core.management.commands.jobs_worker.call_command"),
        # The loop drops stale connections; the test's transaction lives on one.
        patch("core.management.commands.jobs_worker.close_old_connections"),
        patch("core.management.commands.jobs_worker.touch_worker_heartbeat"),
        patch("core.management.commands.jobs_worker.page_refresh_process"),
        patch("core.management.commands.jobs_worker.run_priority_due", return_value=(0, 0)),
        patch("core.management.commands.jobs_worker.time.sleep", side_effect=KeyboardInterrupt),
    ):
        try:
            command.handle()
        except KeyboardInterrupt:
            pass


class RecordStepFailureTests(TestCase):
    def test_the_failure_is_a_dead_job_holding_the_full_error(self):
        record_step_failure("launch-recovery", _failure("relation cb_jobs is locked"), now=NOW)

        row = JobIntent.objects.get()
        self.assertEqual(row.status, JobIntent.Status.DEAD)
        self.assertEqual(row.handler, "worker.launch-recovery")
        self.assertEqual(row.last_error, "RuntimeError")
        self.assertEqual(row.payload["error"], "relation cb_jobs is locked")
        self.assertEqual(row.payload["error_type"], "RuntimeError")
        self.assertEqual(row.payload["traceback"][-1]["function"], "_failure")
        self.assertEqual(row.payload["failures"], 1)

    def test_a_step_failing_on_every_tick_is_one_row_per_ten_minutes(self):
        for seconds in (0, 10, 20):
            record_step_failure(
                "schedule-dispatch", _failure("boom"), now=NOW + timedelta(seconds=seconds)
            )
        record_step_failure("schedule-dispatch", _failure("boom"), now=NOW + timedelta(minutes=10))

        rows = list(JobIntent.objects.order_by("created_at"))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].payload["failures"], 3)
        self.assertEqual(rows[0].payload["first_failed_at"], NOW.isoformat())
        self.assertEqual(
            rows[0].payload["last_failed_at"], (NOW + timedelta(seconds=20)).isoformat()
        )

    def test_an_address_in_the_error_is_masked(self):
        record_step_failure("launch-recovery", _failure("no row for someone@example.com"), now=NOW)

        self.assertEqual(JobIntent.objects.get().payload["error"], "no row for [address]")

    def test_a_record_that_cannot_be_written_never_stops_the_loop(self):
        with (
            patch("core.worker_steps._store", side_effect=OperationalError("database is gone")),
            self.assertLogs("core.worker_steps", level="ERROR") as logs,
        ):
            record_step_failure("launch-recovery", _failure("boom"), now=NOW)

        self.assertIn("could not be recorded (OperationalError)", logs.output[-1])


class WorkerLoopFailureTests(TestCase):
    @override_settings(RELAY_SYNC_SCHEDULES=False, WORKER_LOCAL_SCHEDULES=(HEALTH,))
    def test_a_failing_launch_recovery_is_recorded_and_schedules_still_fire(self):
        with (
            patch(
                "core.management.commands.jobs_worker.recover_launches_from_old_workers",
                side_effect=RuntimeError("recovery query failed"),
            ),
            patch("core.worker_schedules.timezone.now", return_value=NOW),
            patch("community_base.jobs.dispatch._best_effort_submit"),
            self.assertLogs("core.worker_steps", level="ERROR"),
        ):
            _run_one_tick()

        failure = JobIntent.objects.get(handler="worker.launch-recovery")
        self.assertEqual(failure.status, JobIntent.Status.DEAD)
        self.assertEqual(failure.payload["error"], "recovery query failed")
        # The schedule dispatch no longer shares the recovery's fate.
        self.assertTrue(
            JobIntent.objects.filter(handler="accounts.newsletter_sync_health").exists()
        )

    def test_a_failing_schedule_dispatch_is_recorded(self):
        with (
            patch(
                "core.management.commands.jobs_worker.dispatch_due_schedules",
                side_effect=OperationalError("connection refused"),
            ),
            self.assertLogs("core.worker_steps", level="ERROR"),
        ):
            _run_one_tick()

        failure = JobIntent.objects.get(handler="worker.schedule-dispatch")
        self.assertEqual(failure.last_error, "OperationalError")
        self.assertEqual(failure.payload["error"], "connection refused")


@override_settings(RELAY_SYNC_SCHEDULES=False, WORKER_LOCAL_SCHEDULES=(HEALTH, DIGEST))
class ScheduleDispatchFailureTests(TestCase):
    def test_one_schedule_that_cannot_be_queued_is_recorded_and_the_rest_still_fire(self):
        from community_base.jobs import dispatch

        names = {item.name: item for item in registered_schedules()}
        broken = names[HEALTH].handler
        real_dispatch = dispatch.dispatch_after_commit

        def refuse_one(handler, key, payload, *args, **kwargs):
            if handler == broken:
                raise LookupError(f"unknown durable job handler: {handler}")
            return real_dispatch(handler, key, payload, *args, **kwargs)

        # 08:01 UTC: inside the catch-up window of both schedules.
        moment = NOW.replace(hour=8, minute=1)
        with (
            patch("core.worker_schedules.dispatch_after_commit", side_effect=refuse_one),
            patch("community_base.jobs.dispatch._best_effort_submit"),
            self.assertLogs("core.worker_steps", level="ERROR"),
        ):
            queued = dispatch_due_schedules(moment)

        self.assertEqual(queued, 1)
        self.assertTrue(JobIntent.objects.filter(handler=names[DIGEST].handler).exists())
        failure = JobIntent.objects.get(handler="worker.schedule-dispatch")
        self.assertEqual(failure.status, JobIntent.Status.DEAD)
        self.assertEqual(failure.payload["schedule"], HEALTH)
        self.assertIn("unknown durable job handler", failure.payload["error"])
