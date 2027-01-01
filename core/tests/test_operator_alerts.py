"""Operator alerts: one deduplicated ops-alert mail per event and hour, safe fields only."""

from datetime import UTC, datetime, timedelta
from typing import cast
from unittest.mock import patch
from uuid import UUID

from community_base.mail.models import EmailDelivery
from community_base.mail.relay_contacts import RelayContactsError
from django.test import TestCase, override_settings

from core.operator_alerts import (
    GOOGLE_LINK_CONFLICT_ALERT,
    NOTICES_PER_EVENT_HOUR,
    OperatorAlertError,
    notify_operator_alert,
    safe_error_fields,
)

OPS = "ops-bot@ops.example.invalid"
PERSONAL = "owner@example.invalid"
NOW = datetime(2026, 12, 9, 6, 15, tzinfo=UTC)


@override_settings(
    COMMUNITY_BASE={
        "JOBS_BACKEND": "sync",
        "MAIL_BACKEND": "memory",
        "RELAY_BASE_URL": "https://relay.example.invalid",
        "RELAY_API_KEY": "synthetic-key",
        "SITE_KEY": "dtc",
        "SITE_URL": "https://datatalks.club",
        "MAIL_PREFERENCE_RESOLVER": "course_management.mail_preferences.resolve_mail_preference",
    },
    OPS_ALERT_EMAIL=OPS,
    APPLICATION_NOTIFICATION_OPERATORS=[PERSONAL],
)
class OperatorAlertsTests(TestCase):
    def alerts(self):
        return EmailDelivery.objects.filter(purpose="ops-alert").order_by("created_at", "id")

    def test_notice_goes_to_the_ops_mailbox_with_event_and_opaque_identifiers(self):
        delivery_id = UUID("7cd26724-a6bd-4586-bc2f-75ea8b55a632")
        notify_operator_alert(
            "application_notification_failed",
            {"registration_id": 12, "delivery_id": delivery_id},
            now=NOW,
        )
        (alert,) = self.alerts()
        self.assertEqual(alert.recipient_email, OPS)
        self.assertEqual(alert.sender_id, "ops-alerts")
        self.assertEqual(alert.context_data["alert_kind"], "application_notification_failed")
        summary = alert.context_data["alert_summary"]
        self.assertIn(f"- delivery_id: {delivery_id}\n- registration_id: 12", summary)
        self.assertEqual(
            alert.idempotency_key, "operator-alert:application_notification_failed:2026120906"
        )

    def test_google_link_notice_points_to_threshold_log_and_identity_audit(self):
        audit_event_id = UUID("7cd26724-a6bd-4586-bc2f-75ea8b55a632")
        notify_operator_alert(
            GOOGLE_LINK_CONFLICT_ALERT, {"audit_event_id": audit_event_id}, now=NOW
        )

        (alert,) = self.alerts()
        summary = alert.context_data["alert_summary"]
        self.assertIn(f"- audit_event_id: {audit_event_id}", summary)
        self.assertIn(f"website worker logs for {GOOGLE_LINK_CONFLICT_ALERT}", summary)
        self.assertIn("denied accounts.identity.link_conflict events from Google", summary)
        self.assertIn("hour ending at window_end", summary)

    def test_one_notice_per_event_per_hour_not_one_per_registration(self):
        for registration_id in (195167, 195170, 194560):
            notify_operator_alert(
                "registration_contacts_failed", {"registration_id": registration_id}, now=NOW
            )
        notify_operator_alert("newsletter_contacts_failed", {"user_id": 7}, now=NOW)
        notify_operator_alert("newsletter_contacts_failed", {"signup_id": 42}, now=NOW)
        self.assertEqual(
            [a.context_data["alert_kind"] for a in self.alerts()],
            ["registration_contacts_failed", "newsletter_contacts_failed"],
        )
        self.assertIn("registration_id: 195167", self.alerts()[0].context_data["alert_summary"])
        notify_operator_alert(
            "registration_contacts_failed", {"registration_id": 1}, now=NOW + timedelta(hours=1)
        )
        self.assertEqual(self.alerts().count(), 3)

    def test_a_dead_notice_does_not_silence_the_rest_of_the_hour(self):
        notify_operator_alert("registration_contacts_failed", {"registration_id": 1}, now=NOW)
        self.alerts().update(state=EmailDelivery.State.DEAD, reason_code="relay_http_error")
        notify_operator_alert("registration_contacts_failed", {"registration_id": 2}, now=NOW)
        notify_operator_alert("registration_contacts_failed", {"registration_id": 3}, now=NOW)
        alerts = list(self.alerts())
        self.assertEqual(len(alerts), 2)
        self.assertEqual(alerts[1].idempotency_key.rsplit(":", 1)[1], "2026120906-2")
        self.assertIn("registration_id: 2", alerts[1].context_data["alert_summary"])

    def test_a_suppressed_notice_is_not_counted_as_sent(self):
        with patch("course_management.mail_preferences.get_bool_setting", return_value=True):
            with self.assertRaises(OperatorAlertError) as caught:
                notify_operator_alert(
                    "registration_contacts_failed", {"registration_id": 1}, now=NOW
                )
        self.assertEqual(caught.exception.code, "suppressed")
        notify_operator_alert("registration_contacts_failed", {"registration_id": 2}, now=NOW)
        self.assertEqual(
            list(self.alerts().values_list("state", flat=True)),
            [EmailDelivery.State.SUPPRESSED, EmailDelivery.State.PENDING],
        )

    def test_health_run_resends_a_dead_latest_notice_until_it_is_not_dead(self):
        from core.operator_alerts import resend_dead_notices

        notify_operator_alert("registration_contacts_failed", {"registration_id": 9}, now=NOW)
        notify_operator_alert("newsletter_contacts_failed", {"user_id": 3}, now=NOW)
        self.assertEqual(resend_dead_notices(), 0)
        self.alerts().filter(context_data__alert_kind="registration_contacts_failed").update(
            state=EmailDelivery.State.DEAD, reason_code="relay_http_error"
        )
        self.assertEqual(resend_dead_notices(), 1)
        resent = self.alerts().last()
        self.assertTrue(
            resent.idempotency_key.startswith("operator-alert:registration_contacts_failed:resend-")
        )
        self.assertIn("registration_id: 9", resent.context_data["alert_summary"])
        self.assertEqual(resent.state, EmailDelivery.State.PENDING)
        # Pending resend: nothing more to do; a dead resend is retried.
        self.assertEqual(resend_dead_notices(), 0)
        EmailDelivery.objects.filter(pk=resent.pk).update(state=EmailDelivery.State.DEAD)
        self.assertEqual(resend_dead_notices(), 1)
        self.assertEqual(self.alerts().count(), 4)
        # Outside the window an old dead notice is left alone.
        self.assertEqual(resend_dead_notices(now=NOW + timedelta(days=1)), 0)

    def test_every_slot_dead_raises_a_fixed_code(self):
        for _ in range(NOTICES_PER_EVENT_HOUR):
            notify_operator_alert("registration_contacts_failed", {"registration_id": 1}, now=NOW)
            self.alerts().update(state=EmailDelivery.State.DEAD)
        with self.assertRaises(OperatorAlertError) as caught:
            notify_operator_alert("registration_contacts_failed", {"registration_id": 1}, now=NOW)
        self.assertEqual(caught.exception.code, "hourly_budget_exhausted")

    def test_a_concurrent_first_notice_counts_as_delivered(self):
        from community_base.mail.service import MailConflict

        with patch(
            "course_management.package_mail.send_package_mail",
            side_effect=MailConflict("conflict"),
        ):
            notify_operator_alert("registration_contacts_failed", {"registration_id": 1}, now=NOW)

    def test_rejects_untrusted_content_before_queueing(self):
        for event, identifiers in (
            (cast(str, []), {"registration_id": 12}),
            ("arbitrary failure text", {"registration_id": 12}),
            ("registration_contacts_failed", {"email": "synthetic@example.invalid"}),
            ("registration_contacts_failed", {"registration_id": "private data"}),
            ("registration_contacts_failed", {"registration_id": True}),
            ("registration_contacts_failed", {}),
        ):
            with self.subTest(event=event, fields=list(identifiers)):
                with self.assertRaises(OperatorAlertError):
                    notify_operator_alert(event, identifiers, now=NOW)
        self.assertFalse(self.alerts().exists())

    def test_a_person_is_never_the_ops_channel(self):
        for recipient in ("", PERSONAL):
            with self.subTest(recipient=recipient), override_settings(OPS_ALERT_EMAIL=recipient):
                with self.assertRaises(OperatorAlertError) as caught:
                    notify_operator_alert(
                        "registration_contacts_failed", {"registration_id": 1}, now=NOW
                    )
                self.assertEqual(caught.exception.code, "invalid_recipient")
        self.assertFalse(self.alerts().exists())


class SafeErrorFieldsTests(TestCase):
    def test_relay_code_and_status_without_exception_text(self):
        error = RelayContactsError("relay_http_error", status=403)
        self.assertEqual(
            safe_error_fields(error),
            {"error_type": "RelayContactsError", "reason": "relay_http_error", "status": 403},
        )

    def test_free_text_never_becomes_the_reason(self):
        for error in (
            RuntimeError("private recipient@example.invalid"),
            OperatorAlertError("Private Text with spaces"),
        ):
            with self.subTest(error=type(error).__name__):
                fields = safe_error_fields(error)
                self.assertEqual(fields["reason"], "unexpected")
                self.assertNotIn("private", str(fields).lower())
        self.assertEqual(
            safe_error_fields(OperatorAlertError("queue_failed")),
            {"error_type": "OperatorAlertError", "reason": "queue_failed"},
        )
