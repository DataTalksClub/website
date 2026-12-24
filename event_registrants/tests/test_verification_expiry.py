from __future__ import annotations

import uuid
from datetime import timedelta
from io import StringIO

from community_base.events.models import Event, EventHost, EventRegistration, Host
from community_base.jobs.models import JobIntent
from community_base.jobs.registry import registered_schedules
from community_base.mail.models import EmailDelivery
from django.core.management import call_command
from django.test import TestCase, override_settings

from core.worker_schedules import dispatch_due_schedules
from event_registrants import verification_expiry
from events.identity import encode_event_tags

Status = EventRegistration.Status
LIVE = verification_expiry.BACKLOG_BEFORE + timedelta(days=30)


class VerificationExpiryTests(TestCase):
    def setUp(self):
        self.event = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=951,
            slug="expiry-test-event",
            title="Expiry Test Event",
            start_datetime=LIVE + timedelta(days=5),
            status="upcoming",
            description="What the event is about.",
            tags=encode_event_tags(event_type="webinar", season=None, episode=None),
        )
        EventHost.objects.create(
            event=self.event,
            host=Host.objects.create(name="Jane Doe", slug="expiry-test-speaker"),
            role="speaker",
        )

    def seat(self, name, *, status=Status.PENDING_VERIFICATION, expires_at=None):
        return EventRegistration.objects.create(
            event=self.event,
            normalized_email=f"{name}@example.invalid",
            status=status,
            verification_expires_at=expires_at,
        )

    def status_of(self, seat):
        seat.refresh_from_db()
        return seat.status

    def test_an_overdue_unconfirmed_seat_expires_and_a_live_one_stays(self):
        overdue = self.seat("overdue", expires_at=LIVE - timedelta(minutes=1))
        waiting = self.seat("waiting", expires_at=LIVE + timedelta(hours=3))
        confirmed = self.seat("confirmed", status=Status.CONFIRMED)
        version = overdue.version

        self.assertEqual(verification_expiry.expire_overdue(now=LIVE), 1)

        self.assertEqual(self.status_of(overdue), Status.EXPIRED)
        # The version moves on, so a job queued for the pending seat is stale.
        self.assertEqual(overdue.version, version + 1)
        self.assertEqual(self.status_of(waiting), Status.PENDING_VERIFICATION)
        self.assertEqual(self.status_of(confirmed), Status.CONFIRMED)
        # A second run finds nothing left.
        self.assertEqual(verification_expiry.expire_overdue(now=LIVE), 0)

    def test_expiry_sends_no_mail_and_queues_no_job(self):
        self.seat("overdue", expires_at=LIVE - timedelta(minutes=1))

        with self.captureOnCommitCallbacks(execute=True):
            verification_expiry.expire_overdue(now=LIVE)

        self.assertFalse(EmailDelivery.objects.exists())
        self.assertFalse(JobIntent.objects.exists())

    def test_the_schedule_leaves_the_backlog_from_before_it_was_enabled(self):
        backlog = self.seat(
            "backlog", expires_at=verification_expiry.BACKLOG_BEFORE - timedelta(seconds=10)
        )
        fresh = self.seat("fresh", expires_at=verification_expiry.BACKLOG_BEFORE)

        self.assertEqual(verification_expiry.expire_overdue(now=LIVE), 1)

        self.assertEqual(self.status_of(backlog), Status.PENDING_VERIFICATION)
        self.assertEqual(self.status_of(fresh), Status.EXPIRED)

    def test_one_run_is_bounded_and_takes_the_oldest_first(self):
        seats = [
            self.seat(f"seat-{index}", expires_at=LIVE - timedelta(hours=index + 1))
            for index in range(3)
        ]

        self.assertEqual(verification_expiry.expire_overdue(now=LIVE, limit=2), 2)

        self.assertEqual(
            [self.status_of(seat) for seat in seats],
            [Status.PENDING_VERIFICATION, Status.EXPIRED, Status.EXPIRED],
        )

    def test_the_owner_command_counts_the_backlog_and_expires_it_only_on_apply(self):
        backlog = self.seat(
            "backlog", expires_at=verification_expiry.BACKLOG_BEFORE - timedelta(days=3)
        )
        fresh = self.seat("fresh", expires_at=verification_expiry.BACKLOG_BEFORE)

        out = StringIO()
        call_command("expire_event_verifications", "--backlog", stdout=out)
        self.assertIn("overdue pending seats (backlog): 1", out.getvalue())
        self.assertIn("nothing changed", out.getvalue())
        self.assertNotIn("@", out.getvalue())
        self.assertEqual(self.status_of(backlog), Status.PENDING_VERIFICATION)

        out = StringIO()
        call_command("expire_event_verifications", "--backlog", "--apply", stdout=out)
        self.assertIn("expired: 1", out.getvalue())
        self.assertEqual(self.status_of(backlog), Status.EXPIRED)
        # The live seat belongs to the schedule, not to the backlog release.
        self.assertEqual(self.status_of(fresh), Status.PENDING_VERIFICATION)


class VerificationExpiryScheduleTests(TestCase):
    def test_the_site_schedule_replaces_the_unbounded_package_schedule(self):
        schedules = {item.name: item for item in registered_schedules()}

        self.assertEqual(
            schedules[verification_expiry.SCHEDULE_NAME].handler, verification_expiry.HANDLER
        )
        self.assertNotIn(verification_expiry.PACKAGE_SCHEDULE, schedules)

    def test_the_production_worker_fires_it(self):
        from core.tests import test_bootstrap_context

        result = test_bootstrap_context.BootstrapParserTests().import_deployed_settings(
            "production",
            command=(
                "from website.settings import worker; "
                f"assert {verification_expiry.SCHEDULE_NAME!r} in worker.WORKER_LOCAL_SCHEDULES; "
                f"assert {verification_expiry.PACKAGE_SCHEDULE!r} "
                "not in worker.WORKER_LOCAL_SCHEDULES"
            ),
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    @override_settings(
        RELAY_SYNC_SCHEDULES=False, WORKER_LOCAL_SCHEDULES=(verification_expiry.SCHEDULE_NAME,)
    )
    def test_a_worker_tick_queues_the_expiry_job(self):
        dispatch_due_schedules(now=LIVE.replace(minute=15))

        self.assertEqual(
            list(JobIntent.objects.values_list("handler", flat=True)),
            [verification_expiry.HANDLER],
        )
