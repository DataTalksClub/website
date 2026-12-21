"""A blocking reminder batch cannot starve the livestream deadline tick.

Production shape (2026-12-14): ``JOBS_BACKEND=sync``,
``RELAY_SYNC_SCHEDULES=false``. The 5-minute reminder planner fans out to
hundreds of Relay mail sends; each send ran inline inside the single
``jobs_run_due`` oldest-first pass, so the per-minute
``events.livestream_reconcile`` waited behind it (no creations 10:45-11:01
CET) and the heartbeat froze 13:19:30-13:22.

The fix has two existing-mechanism parts, both covered here without any
real mail:
* slow mail handlers are ``JOBS_PARALLEL_HANDLERS``: their dispatch
  defers the inline ``on_commit`` submit, so the planner stays a fast
  DB-only claim, and ``run_due`` runs them on worker threads alongside
  the serial deadline tick;
* each worker tick runs ``run_priority_due`` before the generic
  ``jobs_run_due``: due livestream ticks claim and run first even when
  older bulk jobs are still pending. Claims reuse the durable
  ``lease_token`` conditional update, so retries/restarts keep a single
  keyed claim.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import patch

from community_base.jobs.dispatch import dispatch_after_commit, hash_key
from community_base.jobs.models import JobIntent
from community_base.jobs.registry import JobContext, JobPayload, register_handler
from community_base.jobs.runner import claim_job
from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from core.worker_priority import PRIORITY_HANDLERS, run_priority_due

SLOW_HANDLER = "tests.priority.slow_reminder"
FAST_HANDLER = "tests.priority.fast_tick"

SLOW_CALLS: list[uuid.UUID] = []
FAST_CALLS: list[uuid.UUID] = []


@register_handler(SLOW_HANDLER)
def _slow_reminder(context: JobContext, payload: JobPayload) -> None:
    SLOW_CALLS.append(context.job_id)


@register_handler(FAST_HANDLER)
def _fast_tick(context: JobContext, payload: JobPayload) -> None:
    FAST_CALLS.append(context.job_id)


def _due_intent(handler: str, key: str, *, available_at=None) -> JobIntent:
    return JobIntent.objects.create(
        handler=handler,
        key_hash=hash_key(key),
        payload={"record_id": 1},
        payload_hash=hash_key(f"payload:{key}"),
        available_at=available_at or timezone.now(),
    )


@override_settings(
    COMMUNITY_BASE={
        "JOBS_BACKEND": "sync",
        "JOBS_DEFERRED_HANDLERS": (),
        "JOBS_PARALLEL_HANDLERS": (SLOW_HANDLER,),
    }
)
class WorkerPriorityTests(TestCase):
    def setUp(self) -> None:
        SLOW_CALLS.clear()
        FAST_CALLS.clear()

    def test_slow_dispatch_defers_inline_submit_while_serial_runs_inline(self) -> None:
        """The planner stays fast: slow sends queue, they do not run inline."""

        with (
            patch("community_base.jobs.dispatch._best_effort_submit") as submit,
            self.captureOnCommitCallbacks(execute=True),
            transaction.atomic(),
        ):
            slow, slow_created = dispatch_after_commit(SLOW_HANDLER, "slow:1", {"record_id": 1})
            fast, fast_created = dispatch_after_commit(FAST_HANDLER, "fast:1", {"record_id": 1})
        self.assertTrue(slow_created)
        self.assertTrue(fast_created)
        # Parallel => deferred: no inline submit queued for the slow send.
        submit.assert_called_once()
        slow.refresh_from_db()
        self.assertEqual(slow.status, JobIntent.Status.PENDING)

    def test_priority_tick_runs_first_despite_older_bulk_backlog(self) -> None:
        """Older bulk sends stay pending while the deadline tick completes."""

        now = timezone.now()
        old = now - timedelta(minutes=30)
        for index in range(5):
            _due_intent(SLOW_HANDLER, f"slow-bulk-{index}", available_at=old)
        priority = _due_intent(FAST_HANDLER, "deadline-tick", available_at=now)

        with patch("core.worker_priority.PRIORITY_HANDLERS", (FAST_HANDLER,)):
            found, submitted = run_priority_due()

        self.assertEqual((found, submitted), (1, 1))
        priority.refresh_from_db()
        self.assertEqual(priority.status, JobIntent.Status.SUCCEEDED)
        self.assertEqual(FAST_CALLS, [priority.id])
        self.assertEqual(SLOW_CALLS, [])
        # Bulk is untouched for the generic pass that follows the priority pass.
        self.assertEqual(
            JobIntent.objects.filter(handler=SLOW_HANDLER, status=JobIntent.Status.PENDING).count(),
            5,
        )

    def test_same_key_never_runs_twice_across_retries(self) -> None:
        """Dedup key + lease: one claim wins, a retry keeps the same intent."""

        with transaction.atomic():
            first, created_first = dispatch_after_commit(
                SLOW_HANDLER, "slow:dedup", {"record_id": 7}
            )
            second, created_second = dispatch_after_commit(
                SLOW_HANDLER, "slow:dedup", {"record_id": 7}
            )
        self.assertTrue(created_first)
        self.assertFalse(created_second)
        self.assertEqual(first.id, second.id)

        first_claim = claim_job(first.id, worker_id="worker-a")
        self.assertIsNotNone(first_claim)
        # A second worker (or a restart before the lease expires) cannot
        # claim the same keyed intent while the lease is held.
        self.assertIsNone(claim_job(first.id, worker_id="worker-b"))

    def test_priority_handlers_cover_livestream_deadline_and_its_watchdog(self) -> None:
        self.assertEqual(
            PRIORITY_HANDLERS, ("events.livestream_reconcile", "events.livestream_stall_check")
        )

    def test_worker_settings_keep_mail_sends_parallel(self) -> None:
        from core.tests import test_bootstrap_context

        result = test_bootstrap_context.BootstrapParserTests().import_deployed_settings(
            "production",
            command=(
                "from website.settings import worker; "
                "parallel = worker.COMMUNITY_BASE['JOBS_PARALLEL_HANDLERS']; "
                "assert 'accounts.course_interest_contacts' in parallel; "
                "assert 'accounts.newsletter_consent_checked_contacts' in parallel; "
                "assert 'accounts.newsletter_consent_contacts' in parallel; "
                "assert 'accounts.newsletter_opt_out_contacts' in parallel; "
                "assert 'courses.registration_contacts' in parallel; "
                "assert 'event_registrants.newsletter_contacts' in parallel; "
                "assert 'event_registrants.send_reminder' in parallel; "
                "assert 'event_registrants.stream_calendar_update' in parallel; "
                "assert 'events.dtc_launch_mail_batch' in parallel; "
                "assert 'cb_mail.deliver' in parallel; "
                "assert 'coursework.deadline_action' in parallel; "
                "assert 'coursework.deadline_reminder' in parallel"
            ),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
