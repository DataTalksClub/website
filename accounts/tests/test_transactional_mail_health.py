"""Hysteresis ops alerts for transactional dead mail / durable submit failures.

Extends the sound newsletter ops-alert channel (same purpose, same recipient
guard, counts only): one alert for a burst, one recovery when it clears, no
flood, never to a person's mailbox.  Drills are labelled and ops-only.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from io import StringIO
from unittest.mock import call, patch

from community_base.jobs.models import JobIntent
from community_base.mail.models import EmailDelivery
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.services import newsletter_sync_health as health

OPS = "ops-bot@ops.example.invalid"
PERSONAL = "owner@example.invalid"


def make_dead_delivery(reason="relay_http_error", purpose="event-registration-verify"):
    return EmailDelivery.objects.create(
        idempotency_key=f"dead-{uuid.uuid4().hex}",
        purpose=purpose,
        category="",
        template_key=purpose,
        template_version=1,
        recipient_email="learner@example.invalid",
        context_hash="h",
        context_data={},
        state=EmailDelivery.State.DEAD,
        reason_code=reason,
    )


def make_failed_job(last_error="relay_mail_rejected", handler="cb_mail.deliver"):
    return JobIntent.objects.create(
        handler=handler,
        key_hash=f"k-{uuid.uuid4().hex}",
        payload={},
        payload_hash="h",
        status=JobIntent.Status.DEAD,
        available_at=timezone.now(),
        last_error=last_error,
    )


@override_settings(
    COMMUNITY_BASE={
        "JOBS_BACKEND": "sync",
        "MAIL_BACKEND": "memory",
        "RELAY_BASE_URL": "https://relay.example.invalid",
        "RELAY_API_KEY": "synthetic-key",
        "SITE_KEY": "dtc",
        "SITE_URL": "https://datatalks.club",
    },
    OPS_ALERT_EMAIL=OPS,
    APPLICATION_NOTIFICATION_OPERATORS=[PERSONAL],
)
class TransactionalMailHealthTests(TestCase):
    def ops_alerts(self):
        return EmailDelivery.objects.filter(purpose=health.PURPOSE_OPS_ALERT).order_by(
            "created_at", "id"
        )

    def test_healthy_baseline_does_not_alert(self):
        self.assertEqual(health.transactional_problems(), {})
        self.assertFalse(health.transactional_alert_active())
        self.assertEqual(health.check_and_alert_transactional(), {})
        self.assertFalse(self.ops_alerts().exists())

    def test_dead_delivery_burst_is_one_alert_plus_one_recovery(self):
        make_dead_delivery("relay_http_error")
        make_dead_delivery("relay_mail_rejected")

        problems = health.check_and_alert_transactional()
        self.assertEqual(problems, {"dead_deliveries": 2})
        alerts = list(self.ops_alerts())
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].recipient_email, OPS)
        self.assertEqual(alerts[0].context_data["alert_kind"], health.TRANSACTIONAL_ALERT_KIND)
        self.assertTrue(health.transactional_alert_active())

        # Still bad: no flood, still returns problems, still exactly one alert.
        problems_again = health.check_and_alert_transactional()
        self.assertEqual(problems_again, {"dead_deliveries": 2})
        self.assertEqual(self.ops_alerts().count(), 1)

        # Clears: one recovery, then quiet.
        EmailDelivery.objects.filter(state=EmailDelivery.State.DEAD).delete()
        self.assertEqual(health.check_and_alert_transactional(), {})
        all_alerts = list(self.ops_alerts())
        self.assertEqual(len(all_alerts), 1 + 1)
        self.assertEqual(
            all_alerts[-1].context_data["alert_kind"], health.TRANSACTIONAL_RECOVERY_KIND
        )
        self.assertEqual(all_alerts[-1].recipient_email, OPS)
        self.assertFalse(health.transactional_alert_active())

        self.assertEqual(health.check_and_alert_transactional(), {})
        self.assertEqual(self.ops_alerts().count(), 2)

    def test_submit_failure_spike_alerts_and_recovers(self):
        job1 = make_failed_job("durable_submit_failed", handler="courses.registration_contacts")
        job2 = make_failed_job("validation_error", handler="accounts.newsletter_consent_contacts")

        problems = health.check_and_alert_transactional()
        self.assertEqual(problems.get("failed_jobs"), 2)
        self.assertEqual(self.ops_alerts().count(), 1)
        self.assertEqual(
            self.ops_alerts().first().context_data["alert_kind"],
            health.TRANSACTIONAL_ALERT_KIND,
        )

        # No flood while still bad.
        health.check_and_alert_transactional()
        self.assertEqual(self.ops_alerts().count(), 1)

        JobIntent.objects.filter(pk__in=[job1.pk, job2.pk]).delete()
        health.check_and_alert_transactional()
        self.assertEqual(self.ops_alerts().count(), 2)
        self.assertEqual(
            self.ops_alerts().last().context_data["alert_kind"],
            health.TRANSACTIONAL_RECOVERY_KIND,
        )

    def test_pending_submit_error_is_counted_once_in_two_queries(self):
        job = make_failed_job("durable_submit_failed")
        JobIntent.objects.filter(pk=job.pk).update(status=JobIntent.Status.PENDING)
        with self.assertNumQueries(2):
            self.assertEqual(health.transactional_problems(), {"failed_jobs": 1})

    def test_succeeded_job_with_stale_submit_error_is_not_counted(self):
        # community-base keeps last_error when a job recovers after a failed
        # submit; the recovered job must not page as a failed job.
        job = make_failed_job("durable_submit_failed", handler="cb_mail.deliver")
        JobIntent.objects.filter(pk=job.pk).update(status=JobIntent.Status.SUCCEEDED)
        self.assertEqual(health.transactional_problems(), {})
        self.assertEqual(health.check_and_alert_transactional(), {})
        self.assertFalse(self.ops_alerts().exists())

    def test_replica_transition_rechecks_the_primary_before_queuing(self):
        now = timezone.now()
        with (
            patch.object(health, "_precheck_db", return_value="replica"),
            patch.object(health, "transactional_problems", return_value={"failed_jobs": 1}),
            patch.object(health, "transactional_alert_active", side_effect=[False, True]) as active,
            patch.object(health, "send_ops_alert") as send,
        ):
            health.check_and_alert_transactional(now)
        self.assertEqual(active.call_args_list, [call(now, using="replica"), call(now)])
        send.assert_not_called()

    def test_ops_alert_mails_themselves_do_not_retrigger(self):
        # An ops-alert delivery that itself went dead must not page ops again.
        # Seed a closed (recovered) state so the dead ops-alert row below does
        # not look like an open burst; the check must stay quiet.
        EmailDelivery.objects.create(
            idempotency_key=f"ops-{uuid.uuid4().hex}",
            purpose=health.PURPOSE_OPS_ALERT,
            category="",
            template_key=health.PURPOSE_OPS_ALERT,
            template_version=1,
            recipient_email=OPS,
            context_hash="h",
            context_data={
                "alert_kind": health.TRANSACTIONAL_RECOVERY_KIND,
                "alert_summary": "- recovered: 1",
            },
            state=EmailDelivery.State.DEAD,
            reason_code="relay_http_error",
        )
        self.assertEqual(health.transactional_problems(), {})
        self.assertEqual(health.check_and_alert_transactional(), {})
        # Only the pre-existing dead ops-alert row exists; no new alert queued.
        self.assertEqual(self.ops_alerts().count(), 1)

    def test_ops_alert_uses_configured_alerts_relay_sender(self):
        with override_settings(OPS_ALERT_RELAY_SENDER_ID="42"):
            call_command("newsletter_sync_health", "--transactional-test-alert", stdout=StringIO())
        self.assertEqual(self.ops_alerts().get().sender_id, "42")

    def test_ops_alert_defaults_to_dedicated_alerts_sender(self):
        # The dev mailbox refuses hello@datatalks.club; the shipped default is
        # the website client's dedicated alerts@dtcdev.click sender id.
        from website.settings import operator_alerts

        self.assertEqual(operator_alerts.OPS_ALERT_RELAY_SENDER_ID, "ops-alerts")
        call_command("newsletter_sync_health", "--transactional-test-alert", stdout=StringIO())
        self.assertEqual(self.ops_alerts().get().sender_id, "ops-alerts")

    def test_drill_is_labelled_and_ops_only_and_never_personal(self):
        output = StringIO()
        call_command("newsletter_sync_health", "--transactional-test-alert", stdout=output)
        alert = self.ops_alerts().get()
        self.assertEqual(alert.recipient_email, OPS)
        self.assertEqual(alert.context_data["alert_kind"], health.TRANSACTIONAL_TEST_KIND)
        self.assertNotIn(PERSONAL, alert.recipient_email)
        # No mail anywhere else, in particular never to the personal mailbox.
        self.assertEqual(EmailDelivery.objects.exclude(recipient_email=OPS).count(), 0)
        self.assertFalse(EmailDelivery.objects.filter(recipient_email=PERSONAL).exists())

    def test_personal_address_is_refused_as_ops_channel(self):
        for recipient in (PERSONAL, "", "not-an-address"):
            with self.subTest(recipient=recipient), override_settings(OPS_ALERT_EMAIL=recipient):
                with self.assertRaises(health.OpsAlertRecipientError):
                    health.send_transactional_test_alert()
        self.assertFalse(self.ops_alerts().exists())

    def test_null_job_ops_alert_does_not_suppress_job_signal(self):
        # A NULL in the ops-delivery job id subquery must not wipe the whole
        # NOT IN filter: a jobless ops-alert row coexists with a real signal.
        EmailDelivery.objects.create(
            idempotency_key=f"ops-null-{uuid.uuid4().hex}",
            purpose=health.PURPOSE_OPS_ALERT,
            category="",
            template_key=health.PURPOSE_OPS_ALERT,
            template_version=1,
            recipient_email=OPS,
            context_hash="h",
            context_data={
                "alert_kind": health.TRANSACTIONAL_RECOVERY_KIND,
                "alert_summary": "- recovered: 1",
            },
            state=EmailDelivery.State.DEAD,
            reason_code="relay_http_error",
            job=None,
        )
        make_failed_job("relay_mail_rejected", handler="cb_mail.deliver")
        problems = health.check_and_alert_transactional()
        self.assertEqual(problems.get("failed_jobs"), 1)
        firing = sum(
            1
            for c in self.ops_alerts().values_list("context_data", flat=True)
            if isinstance(c, dict) and c.get("alert_kind") == health.TRANSACTIONAL_ALERT_KIND
        )
        self.assertEqual(firing, 1)

    def test_stale_dead_rows_age_out_and_recover(self):
        old = timezone.now() - timedelta(minutes=61)
        delivery = make_dead_delivery("relay_http_error")
        EmailDelivery.objects.filter(pk=delivery.pk).update(updated_at=old)
        # Outside the 60-minute lookback: healthy, no alert.
        self.assertEqual(health.transactional_problems(), {})
        self.assertEqual(health.check_and_alert_transactional(), {})
        self.assertFalse(self.ops_alerts().exists())


class DeadDeliveryListingTests(TestCase):
    """AC2 (intake d44bb080): list dead edge-block rows by id, never addresses."""

    def test_lists_ids_in_window_without_personal_data(self):
        now = timezone.now()
        since = now - timedelta(days=2)
        until = now + timedelta(hours=1)
        target = make_dead_delivery("relay_http_error", purpose="course-registration-confirmation")
        EmailDelivery.objects.filter(pk=target.pk).update(updated_at=now - timedelta(hours=1))
        other = make_dead_delivery("relay_mail_rejected", purpose="course-registered")
        EmailDelivery.objects.filter(pk=other.pk).update(updated_at=now - timedelta(hours=2))

        deliveries = health.list_dead_transactional_deliveries(since=since, until=until)

        ids = {row["id"] for row in deliveries}
        self.assertEqual(ids, {str(target.pk), str(other.pk)})
        for row in deliveries:
            self.assertEqual(
                set(row),
                {"id", "purpose", "reason_code", "created_at", "updated_at"},
            )
        self.assertNotIn("learner@example.invalid", json.dumps(deliveries))

    def test_excludes_ops_alerts_outside_reasons_and_outside_window(self):
        now = timezone.now()
        since = now - timedelta(days=2)
        until = now + timedelta(hours=1)
        ops = EmailDelivery.objects.create(
            idempotency_key=f"ops-{uuid.uuid4().hex}",
            purpose=health.PURPOSE_OPS_ALERT,
            category="",
            template_key=health.PURPOSE_OPS_ALERT,
            template_version=1,
            recipient_email=OPS,
            context_hash="h",
            context_data={},
            state=EmailDelivery.State.DEAD,
            reason_code="relay_http_error",
        )
        EmailDelivery.objects.filter(pk=ops.pk).update(updated_at=now - timedelta(hours=1))
        pending = make_dead_delivery("relay_http_error")
        EmailDelivery.objects.filter(pk=pending.pk).update(
            state=EmailDelivery.State.PENDING, updated_at=now - timedelta(hours=1)
        )
        stale = make_dead_delivery("relay_http_error")
        EmailDelivery.objects.filter(pk=stale.pk).update(updated_at=since - timedelta(hours=1))

        deliveries = health.list_dead_transactional_deliveries(since=since, until=until)

        self.assertEqual(deliveries, [])

    def test_reason_filter_and_command_output_carry_no_addresses(self):
        now = timezone.now()
        since = now - timedelta(days=2)
        until = now + timedelta(hours=1)
        target = make_dead_delivery("relay_http_error")
        EmailDelivery.objects.filter(pk=target.pk).update(updated_at=now - timedelta(hours=1))
        rejected = make_dead_delivery("relay_mail_rejected")
        EmailDelivery.objects.filter(pk=rejected.pk).update(updated_at=now - timedelta(hours=1))

        filtered = health.list_dead_transactional_deliveries(
            since=since, until=until, reasons=["relay_http_error"]
        )
        self.assertEqual([row["id"] for row in filtered], [str(target.pk)])

        output = StringIO()
        call_command(
            "transactional_dead_deliveries",
            f"--since={since.isoformat()}",
            f"--until={until.isoformat()}",
            "--reason=relay_http_error",
            stdout=output,
        )
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["deliveries"][0]["id"], str(target.pk))
        self.assertNotIn("learner@example.invalid", output.getvalue())

    def test_rejects_an_empty_or_inverted_window(self):
        now = timezone.now()
        with self.assertRaises(ValueError):
            health.list_dead_transactional_deliveries(since=now, until=now)
        with self.assertRaises(ValueError):
            health.list_dead_transactional_deliveries(since=now, until=now - timedelta(hours=1))
