import json
from datetime import timedelta
from typing import cast
from unittest.mock import patch

from community_base.jobs.registry import JobContext
from django.test import TestCase
from django.utils import timezone

from accounts.identity_monitoring import ACTION, ALERT, monitor_google_link_conflicts
from core.models import AuditEvent
from core.safe_logging import SafeJsonFormatter


class GoogleLinkConflictsMonitoringTests(TestCase):
    def _deny(self, provider: str = "google") -> AuditEvent:
        return AuditEvent.objects.create(
            action=ACTION,
            target_type="accounts.identity",
            outcome=AuditEvent.Outcome.DENIED,
            metadata={"provider": provider, "reason": "verified_owner_ambiguous"},
        )

    def test_isolated_or_old_denials_do_not_send_an_alert(self) -> None:
        self._deny()
        self._deny("github")
        with (
            patch("accounts.identity_monitoring.notify_operator_alert") as notify,
            patch("accounts.identity_monitoring.record_event") as record,
        ):
            monitor_google_link_conflicts(cast(JobContext, None), {})
            notify.assert_not_called()
            record.assert_called_once_with(
                "auth.google_link_conflict_window", properties={"count": 1}
            )

        with (
            patch(
                "accounts.identity_monitoring.timezone.now",
                return_value=timezone.now() + timedelta(hours=2),
            ),
            patch("accounts.identity_monitoring.notify_operator_alert") as notify,
            patch("accounts.identity_monitoring.record_event") as record,
        ):
            monitor_google_link_conflicts(cast(JobContext, None), {})
            notify.assert_not_called()
            record.assert_called_once_with(
                "auth.google_link_conflict_window", properties={"count": 0}
            )

    def test_repeated_denials_alert_with_only_an_opaque_audit_reference(self) -> None:
        first = self._deny()
        self._deny()
        self._deny("github")
        now = timezone.now()
        with (
            patch("accounts.identity_monitoring.timezone.now", return_value=now),
            patch("accounts.identity_monitoring.notify_operator_alert") as notify,
            patch("accounts.identity_monitoring.record_event") as record,
            self.assertLogs("accounts.identity_monitoring", level="WARNING") as logs,
        ):
            monitor_google_link_conflicts(cast(JobContext, None), {})
        (log,) = logs.records
        payload = json.loads(SafeJsonFormatter().format(log))
        self.assertEqual(payload["message"], ALERT)
        self.assertEqual(payload["audit_event_id"], str(first.pk))
        self.assertEqual(payload["count"], 2)
        self.assertEqual(payload["window_end"], now.isoformat())
        notify.assert_called_once_with(ALERT, {"audit_event_id": first.pk}, now=now)
        record.assert_called_once_with("auth.google_link_conflict_window", properties={"count": 2})
