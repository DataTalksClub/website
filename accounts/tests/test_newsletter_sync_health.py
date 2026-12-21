"""Focused regression tests: retired reconciliation, job-failure health alerts."""

from __future__ import annotations

import json
from datetime import timedelta
from io import StringIO

from community_base.jobs.models import JobIntent
from community_base.jobs.registry import registered_handler_names, registered_schedules
from community_base.mail.models import EmailDelivery
from django.core.management import call_command, get_commands
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

import accounts.newsletter_jobs  # noqa: F401  (registers handlers + schedules)
from accounts.services import newsletter_sync_health as health
from accounts.tests.relay_fixtures import RELAY_SETTINGS
from event_registrants.tests.test_registrant_mail import RegistrantMailTestCase

RECONCILE_JOB_HANDLER = "accounts.newsletter_reconcile"
RECONCILE_SCHEDULE = "accounts.newsletter-reconcile"


class ReconcileRetiredTests(SimpleTestCase):
    def test_reconcile_job_handler_is_no_longer_registered(self):
        self.assertNotIn(RECONCILE_JOB_HANDLER, registered_handler_names())
        self.assertNotIn("newsletter_reconcile", get_commands())

    def test_reconcile_schedule_is_no_longer_registered(self):
        self.assertNotIn(RECONCILE_SCHEDULE, {item.name for item in registered_schedules()})

    def test_health_schedule_still_registered(self):
        self.assertIn(health.HEALTH_HANDLER, {item.handler for item in registered_schedules()})

    def test_reconcile_handler_not_in_monitored_job_lists(self):
        self.assertNotIn(RECONCILE_JOB_HANDLER, health.PUSH_HANDLERS)
        self.assertNotIn(RECONCILE_JOB_HANDLER, health.TRANSACTIONAL_JOB_HANDLERS)
        self.assertIn("accounts.course_interest_contacts", health.PUSH_HANDLERS)
        self.assertIn("accounts.course_interest_contacts", health.TRANSACTIONAL_JOB_HANDLERS)


OPS = "ops-bot@ops.example.invalid"


@override_settings(
    COMMUNITY_BASE=RELAY_SETTINGS,
    OPS_ALERT_EMAIL=OPS,
    APPLICATION_NOTIFICATION_OPERATORS=["owner@example.invalid"],
)
class HealthAlertsJobFailuresOnlyTests(RegistrantMailTestCase):
    def test_health_does_not_depend_on_historical_runs(self):
        self.assertEqual(health.check_and_alert(), {})
        self.assertFalse(self.alerts().exists())

    def alerts(self):
        return EmailDelivery.objects.filter(purpose=health.PURPOSE_OPS_ALERT)

    def test_health_run_survives_a_failing_operator_alert_resend(self):
        from unittest.mock import patch as _patch

        from accounts.newsletter_jobs import dispatch_newsletter_sync_health

        with (
            _patch("core.operator_alerts.resend_dead_notices", side_effect=RuntimeError("x")),
            _patch.object(health, "check_and_alert") as newsletter,
            _patch.object(health, "check_and_alert_transactional") as transactional,
            self.assertLogs("accounts.newsletter_jobs", level="ERROR") as logs,
        ):
            dispatch_newsletter_sync_health(None, {})  # type: ignore[arg-type]
        newsletter.assert_called_once()
        transactional.assert_called_once()
        self.assertIn("operator_alert_resend_failed", logs.output[0])

    def test_changed_counts_in_the_same_period_do_not_crash_the_health_run(self):
        # Production 7-9 Dec 2026 (intake a7543ac4): the daily gap count
        # changed between runs, the period key collided with a new context,
        # MailConflict killed every health run and the transactional check
        # after it.
        first = health.send_ops_alert(health.ALERT_KIND, {"gaps": 2}, period="gaps-20261209")
        again = health.send_ops_alert(health.ALERT_KIND, {"gaps": 7}, period="gaps-20261209")
        self.assertEqual(getattr(again, "pk", None), getattr(first, "pk", object()))
        self.assertEqual(self.alerts().count(), 1)

    def test_push_job_failed_or_pending_over_30_minutes_alerts_ops(self):
        for status, handler in (
            (JobIntent.Status.FAILED, "courses.registration_contacts"),
            (JobIntent.Status.PENDING, "accounts.course_interest_contacts"),
        ):
            JobIntent.objects.create(
                handler=handler,
                key_hash=f"k-{status}",
                payload={"registration_id": 1},
                payload_hash="h",
                status=status,
                available_at=timezone.now(),
            )
        # A fresh job is not stuck yet.
        self.assertEqual(health.sync_problems(), {})
        JobIntent.objects.update(created_at=timezone.now() - timedelta(minutes=31))

        problems = health.check_and_alert()
        self.assertEqual(problems, {"stuck_push_jobs": 2})
        self.assertEqual(list(self.alerts().values_list("recipient_email", flat=True)), [OPS])

    def test_course_interest_contact_job_failure_alerts_ops_by_signup_id(self):
        from unittest.mock import patch as _patch

        from community_base.jobs.runner import RetryableJobError
        from community_base.mail.relay_contacts import RelayContactsError

        from accounts.newsletter_jobs import dispatch_course_interest_contacts

        with (
            _patch(
                "accounts.services.course_interest.sync_confirmed_interest",
                side_effect=RelayContactsError("relay_timeout", retryable=True),
            ),
            self.assertLogs("accounts.services.newsletter_relay", level="ERROR") as logs,
            self.assertRaises(RetryableJobError),
        ):
            dispatch_course_interest_contacts(None, {"signup_id": 88})  # type: ignore[arg-type]
        self.assertFalse(
            any("newsletter_contacts_alert_failed" in line for line in logs.output),
            logs.output,
        )
        alert = self.alerts().get()
        self.assertEqual(alert.context_data["alert_kind"], "newsletter_contacts_failed")
        self.assertIn("- signup_id: 88", alert.context_data["alert_summary"])

    def test_test_firing_goes_only_to_the_ops_mailbox(self):
        output = StringIO()
        call_command("newsletter_sync_health", "--test-alert", stdout=output)

        alert = self.alerts().get()
        self.assertEqual(alert.recipient_email, OPS)
        self.assertEqual(alert.context_data["alert_kind"], health.TEST_KIND)
        self.assertEqual(EmailDelivery.objects.exclude(recipient_email=OPS).count(), 0)
        self.assertEqual(json.loads(output.getvalue())["ops_domain"], "ops.example.invalid")

    def test_a_persons_address_is_refused_as_the_ops_channel(self):
        for recipient in ("owner@example.invalid", "", "not-an-address"):
            with self.subTest(recipient=recipient), override_settings(OPS_ALERT_EMAIL=recipient):
                with self.assertRaises(health.OpsAlertRecipientError):
                    health.send_test_alert()
        self.assertFalse(self.alerts().exists())
