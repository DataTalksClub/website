from __future__ import annotations

import json
import logging
from unittest.mock import Mock, patch

from community_base.jobs import dispatch as dispatch_module
from community_base.jobs.models import JobIntent
from django.test import TestCase, override_settings
from django.utils import timezone

from core.safe_logging import SafeJsonFormatter

TEST_RELAY_SETTINGS = {
    "JOBS_BACKEND": "relay",
    "RELAY_BASE_URL": "https://relay.example.invalid",
    "RELAY_API_KEY": "relay_pub123_supersecretapikeyvalue",
    "SITE_KEY": "dtc",
    "SITE_URL": "https://datatalks.club",
}


class RelayDiagnosticsTests(TestCase):
    @override_settings(COMMUNITY_BASE=TEST_RELAY_SETTINGS)
    def test_durable_job_submit_failed_logs_relay_code_status_and_fields_without_secrets_or_pii(
        self,
    ) -> None:
        intent = JobIntent.objects.create(
            handler="accounts.newsletter_sync",
            payload={"email": "student-pii@example.com"},
            payload_hash="a" * 64,
            key_hash="b" * 64,
            available_at=timezone.now(),
        )

        mock_response = Mock()
        mock_response.status_code = 400
        mock_response.json.return_value = {
            "error": {
                "code": "validation_error",
                "fields": {
                    "url": "origin_not_configured",
                    "recipient": "student-pii@example.com",
                },
            }
        }

        formatter = SafeJsonFormatter()
        with (
            patch(
                "community_base.jobs.relay.RequestsTransport.request",
                return_value=mock_response,
            ),
            self.assertLogs(dispatch_module.logger, level=logging.WARNING) as captured,
        ):
            ok = dispatch_module._best_effort_submit(intent.id)

        self.assertFalse(ok)
        self.assertEqual(len(captured.records), 1)
        record = captured.records[0]
        self.assertEqual(record.getMessage(), "durable_job_submit_failed")
        self.assertEqual(getattr(record, "relay_error_code", None), "validation_error")
        self.assertEqual(getattr(record, "http_status", None), 400)
        self.assertEqual(getattr(record, "validation_fields", {})["url"], "origin_not_configured")

        rendered = formatter.format(record)
        parsed = json.loads(rendered)
        self.assertEqual(parsed["message"], "durable_job_submit_failed")
        self.assertEqual(parsed["relay_error_code"], "validation_error")
        self.assertEqual(parsed["http_status"], 400)
        self.assertEqual(parsed["validation_fields"]["url"], "origin_not_configured")
        self.assertNotIn("supersecretapikeyvalue", rendered)
        self.assertNotIn("relay_pub123", rendered)
        self.assertNotIn("student-pii@example.com", rendered)

    @override_settings(COMMUNITY_BASE=TEST_RELAY_SETTINGS)
    def test_durable_job_submit_failed_logs_code_on_connection_error(self) -> None:
        import requests

        intent = JobIntent.objects.create(
            handler="accounts.newsletter_sync",
            payload={"email": "student-pii@example.com"},
            payload_hash="c" * 64,
            key_hash="d" * 64,
            available_at=timezone.now(),
        )

        with (
            patch(
                "community_base.jobs.relay.RequestsTransport.request",
                side_effect=requests.ConnectionError("boom"),
            ),
            self.assertLogs(dispatch_module.logger, level=logging.WARNING) as captured,
        ):
            ok = dispatch_module._best_effort_submit(intent.id)

        self.assertFalse(ok)
        record = captured.records[0]
        self.assertEqual(getattr(record, "relay_error_code", None), "relay_unavailable")
        self.assertFalse(hasattr(record, "http_status"))

    @override_settings(COMMUNITY_BASE=TEST_RELAY_SETTINGS)
    def test_durable_job_submit_failed_redacts_list_pii_and_tokens_in_validation_fields(
        self,
    ) -> None:
        intent = JobIntent.objects.create(
            handler="accounts.newsletter_sync",
            payload={"email": "another-student@example.com"},
            payload_hash="e" * 64,
            key_hash="f" * 64,
            available_at=timezone.now(),
        )

        mock_response = Mock()
        mock_response.status_code = 400
        mock_response.json.return_value = {
            "error": {
                "code": "validation_error",
                "fields": {
                    "url": "origin_not_configured",
                    "recipients": ["first@example.com", "second@example.com"],
                    "auth": "Bearer supersecretbearertoken",
                },
            }
        }

        formatter = SafeJsonFormatter()
        with (
            patch(
                "community_base.jobs.relay.RequestsTransport.request",
                return_value=mock_response,
            ),
            self.assertLogs(dispatch_module.logger, level=logging.WARNING) as captured,
        ):
            ok = dispatch_module._best_effort_submit(intent.id)

        self.assertFalse(ok)
        rendered = formatter.format(captured.records[0])
        parsed = json.loads(rendered)
        self.assertEqual(parsed["relay_error_code"], "validation_error")
        self.assertEqual(parsed["http_status"], 400)
        self.assertEqual(parsed["validation_fields"]["url"], "origin_not_configured")
        self.assertNotIn("first@example.com", rendered)
        self.assertNotIn("second@example.com", rendered)
        self.assertNotIn("supersecretbearertoken", rendered)
