from __future__ import annotations

import uuid
from datetime import timedelta

from community_base.events.models import Event, EventHost, EventRegistration, EventReminder, Host
from django.test import TestCase
from django.utils import timezone

from event_registrants.registrant_mail import (
    plan_due_reminders,
    reconcile_pending_reminders,
)
from events.identity import encode_event_tags


class ReminderReconciliationTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.event = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=950,
            slug="reminder-test-event",
            title="Reminder Test Event",
            start_datetime=self.now + timedelta(hours=20),
            status="upcoming",
            # A complete event (type, speaker, description): PostgreSQL checks
            # the rule at COMMIT, which TestCase forces at teardown.
            description="What the event is about.",
            tags=encode_event_tags(event_type="webinar", season=None, episode=None),
        )
        EventHost.objects.create(
            event=self.event,
            host=Host.objects.create(name="Jane Doe", slug="reminder-test-speaker"),
            role="speaker",
        )
        self.registration = EventRegistration.objects.create(
            event=self.event,
            normalized_email="attendee@dtc.test",
            status=EventRegistration.Status.CONFIRMED,
            verified_at=self.now - timedelta(days=2),
        )

    def test_reschedule_and_cancel_reconcile_without_double_sends(self):
        created = plan_due_reminders(now=self.now)
        self.assertEqual(created, 1)
        reminder = EventReminder.objects.get(registration=self.registration, interval="24h")
        self.assertEqual(reminder.status, EventReminder.Status.PENDING)

        # Reschedule event forward by 3 hours -> pending reminder updates scheduled_for.
        self.event.start_datetime = self.event.start_datetime + timedelta(hours=3)
        self.event.save(update_fields=("start_datetime",))
        reconciled, skipped = reconcile_pending_reminders(now=self.now)
        self.assertEqual(reconciled, 1)
        self.assertEqual(skipped, 0)
        reminder.refresh_from_db()
        self.assertEqual(reminder.scheduled_for, self.event.start_datetime - timedelta(hours=24))

        # Planning again does not duplicate.
        self.assertEqual(plan_due_reminders(now=self.now), 0)
        self.assertEqual(EventReminder.objects.filter(registration=self.registration).count(), 1)

        # Cancel event -> pending reminder becomes SKIPPED.
        self.event.status = "cancelled"
        self.event.save(update_fields=("status",))
        reconciled2, skipped2 = reconcile_pending_reminders(now=self.now)
        self.assertEqual(reconciled2, 0)
        self.assertEqual(skipped2, 1)
        reminder.refresh_from_db()
        self.assertEqual(reminder.status, EventReminder.Status.SKIPPED)
        self.assertEqual(reminder.reason, "event_inactive")


class ReconcileUsesSharedAtomicPolicyTests(TestCase):
    """DTC reconciles through the shared planner, which opens its own transaction.

    The PostgreSQL proof (``select_for_update`` outside ``atomic`` raises
    ``TransactionManagementError``) lives with the shared module in
    community-base; here the site path must go through it.
    """

    def test_reconcile_and_plan_enter_the_shared_atomic_block(self):
        from unittest import mock

        from community_base.events import reminder_planning

        with mock.patch.object(
            reminder_planning.transaction, "atomic", wraps=reminder_planning.transaction.atomic
        ) as atomic:
            reconcile_pending_reminders(now=timezone.now())
            self.assertEqual(atomic.call_count, 1)
            plan_due_reminders(now=timezone.now())
            self.assertGreaterEqual(atomic.call_count, 2)


class AttendeeReminderScheduleIsActiveInProductionTests(TestCase):
    """Production fires only the worker allowlist (core.worker_schedules)."""

    def test_the_attendee_planner_is_registered_and_allowlisted(self):
        from community_base.jobs.registry import registered_schedules

        from core.tests import test_bootstrap_context

        name = "event_registrants.plan_reminders.every_5_minutes"
        definition = next(d for d in registered_schedules() if d.name == name)
        self.assertEqual(definition.handler, "event_registrants.plan_reminders")
        result = test_bootstrap_context.BootstrapParserTests().import_deployed_settings(
            "production",
            command=(
                "from website.settings import worker; "
                f"assert {name!r} in worker.WORKER_LOCAL_SCHEDULES; "
                "assert 'event_registrants.plan_host_reminders.every_minute' "
                "in worker.WORKER_LOCAL_SCHEDULES"
            ),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
