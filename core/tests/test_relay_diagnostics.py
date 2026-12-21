from __future__ import annotations

import json
import logging
import threading
from unittest.mock import Mock, patch

from community_base.jobs import dispatch as dispatch_module
from community_base.jobs.backends import relay as relay_backend
from community_base.jobs.models import JobIntent
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from core.safe_logging import SafeJsonFormatter

TEST_RELAY_SETTINGS = {
    "JOBS_BACKEND": "relay",
    "RELAY_SUBMIT_ASYNC": False,
    "RELAY_BASE_URL": "https://relay.example.invalid",
    "RELAY_API_KEY": "relay_pub123_supersecretapikeyvalue",
    "SITE_KEY": "dtc",
    "SITE_URL": "https://datatalks.club",
}

TEST_ASYNC_RELAY_SETTINGS = {
    **TEST_RELAY_SETTINGS,
    "RELAY_SUBMIT_ASYNC": True,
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

    def _submit_with_response(self, status: int, document, key: str):
        intent = JobIntent.objects.create(
            handler="accounts.newsletter_sync",
            payload={},
            payload_hash=key * 64,
            key_hash=chr(ord(key) + 1) * 64,
            available_at=timezone.now(),
        )
        response = Mock()
        response.status_code = status
        if document is None:
            response.json.side_effect = ValueError("not json")
            response.text = "<html>Request blocked</html>"
        else:
            response.json.return_value = document
        with (
            patch("community_base.jobs.relay.RequestsTransport.request", return_value=response),
            self.assertLogs(dispatch_module.logger, level=logging.WARNING),
        ):
            # the exception itself is swallowed by the submit wrapper; read it
            # from the client directly instead
            from community_base.jobs.backends import get_backend

            backend = get_backend()
            caught: Exception | None
            try:
                backend.submit(intent.id)
            except Exception as error:  # noqa: BLE001
                caught = error
            else:
                caught = None
            dispatch_module._best_effort_submit(intent.id)
        return caught

    @override_settings(COMMUNITY_BASE=TEST_RELAY_SETTINGS)
    def test_bare_edge_403_is_retryable(self) -> None:
        error = self._submit_with_response(403, None, "e")
        self.assertIsNotNone(error)
        self.assertEqual(error.code, "relay_http_error")
        self.assertEqual(error.status, 403)
        self.assertTrue(error.retryable)

    @override_settings(COMMUNITY_BASE=TEST_RELAY_SETTINGS)
    def test_json_403_from_relay_stays_a_refusal(self) -> None:
        error = self._submit_with_response(403, {"error": {"code": "forbidden"}}, "g")
        self.assertIsNotNone(error)
        self.assertEqual(error.code, "relay_http_error")
        self.assertFalse(error.retryable)

    @override_settings(COMMUNITY_BASE=TEST_RELAY_SETTINGS)
    def test_validation_400_stays_non_retryable(self) -> None:
        error = self._submit_with_response(
            400, {"error": {"code": "validation_error", "fields": {"x": "required"}}}, "i"
        )
        self.assertFalse(error.retryable)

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

    def test_contacts_client_records_failure_and_makes_bare_edge_errors_retryable_without_pii(
        self,
    ) -> None:
        import requests
        from community_base.mail.relay_contacts import RelayContactsClient, RelayContactsError

        from core.models import RelayRequestFailure

        client = RelayContactsClient(
            "https://relay.example.invalid",
            "relay_nl123_supersecretnewsletterkey",
            "dtc-newsletter",
        )
        edge_504 = Mock(status_code=504, headers={"x-cache": "Error from cloudfront"})
        edge_504.json.side_effect = ValueError("not json")
        edge_504.text = "<html><body>Gateway Timeout student-pii@example.com</body></html>"

        with patch.object(client.transport, "request", return_value=edge_504):
            with self.assertRaises(RelayContactsError) as caught_504:
                client.upsert_contact(
                    "student-pii@example.com",
                    "dtc",
                    status="subscribed",
                    verified=True,
                )
        self.assertEqual(caught_504.exception.code, "relay_http_error")
        self.assertEqual(caught_504.exception.status, 504)
        self.assertTrue(caught_504.exception.retryable)

        edge_403 = Mock(status_code=403, headers={"x-cache": "Error from cloudfront"})
        edge_403.json.side_effect = ValueError("not json")
        edge_403.text = "<html>Request blocked</html>"
        with patch.object(client.transport, "request", return_value=edge_403):
            with self.assertRaises(RelayContactsError) as caught_403:
                client.contact_preferences("student-pii@example.com", "dtc")
        self.assertEqual(caught_403.exception.code, "relay_http_error")
        self.assertEqual(caught_403.exception.status, 403)
        self.assertTrue(caught_403.exception.retryable)

        json_403 = Mock(status_code=403, headers={})
        json_403.json.return_value = {"error": {"code": "forbidden"}}
        with patch.object(client.transport, "request", return_value=json_403):
            with self.assertRaises(RelayContactsError) as caught_json_403:
                client.contact_preferences("student-pii@example.com", "dtc")
        self.assertFalse(caught_json_403.exception.retryable)

        with patch.object(
            client.transport, "request", side_effect=requests.Timeout("student-pii@example.com")
        ):
            with self.assertRaises(RelayContactsError) as caught_timeout:
                client.upsert_contact("student-pii@example.com", "dtc", status="subscribed")
        self.assertEqual(caught_timeout.exception.code, "relay_ack_unknown")
        self.assertTrue(caught_timeout.exception.ambiguous)

        rows = list(RelayRequestFailure.objects.order_by("id"))
        self.assertEqual(
            [(row.method, row.path, row.status, row.error_code) for row in rows],
            [
                ("POST", "/api/contacts", 504, "relay_http_error"),
                ("GET", "/api/contacts/preferences", 403, "relay_http_error"),
                ("GET", "/api/contacts/preferences", 403, "relay_http_error"),
                ("POST", "/api/contacts", None, "relay_ack_unknown"),
            ],
        )
        self.assertIn("[Error from cloudfront] Gateway Timeout", rows[0].detail)
        for row in rows:
            self.assertNotIn("student-pii@example.com", row.detail)
            self.assertNotIn("supersecretnewsletterkey", row.detail)


class RelayDiagnosticsAsyncTests(TransactionTestCase):
    def tearDown(self) -> None:
        relay_backend.reset_async_submitter(wait=True)
        super().tearDown()

    @override_settings(COMMUNITY_BASE=TEST_ASYNC_RELAY_SETTINGS)
    def test_best_effort_submit_uses_async_executor_off_request_thread(self) -> None:
        intent = JobIntent.objects.create(
            handler="accounts.newsletter_sync",
            payload={"email": "student-pii@example.com"},
            payload_hash="1" * 64,
            key_hash="2" * 64,
            available_at=timezone.now(),
        )
        caller_thread_id = threading.get_ident()
        worker_threads: list[tuple[int, str]] = []
        started = threading.Event()
        release = threading.Event()

        def fake_request(*_args, **_kwargs):
            worker_threads.append((threading.get_ident(), threading.current_thread().name))
            started.set()
            release.wait(timeout=5.0)
            response = Mock()
            response.status_code = 202
            response.json.return_value = {"id": "relay-task-async-1", "status": "queued"}
            return response

        with patch("community_base.jobs.relay.RequestsTransport.request", side_effect=fake_request):
            ok = dispatch_module._best_effort_submit(intent.id)
            self.assertTrue(ok)
            self.assertTrue(started.wait(timeout=5.0))
            release.set()
            relay_backend.wait_for_async_submits(timeout=5.0)

        self.assertEqual(len(worker_threads), 1)
        self.assertNotEqual(worker_threads[0][0], caller_thread_id)
        self.assertTrue(worker_threads[0][1].startswith("cb-relay-submit"))
        intent.refresh_from_db()
        self.assertEqual(intent.status, JobIntent.Status.SUBMITTED)
        self.assertEqual(intent.external_id, "relay-task-async-1")

    @override_settings(COMMUNITY_BASE=TEST_ASYNC_RELAY_SETTINGS)
    def test_async_submit_failure_logs_structured_details_and_persists_last_error(self) -> None:
        intent = JobIntent.objects.create(
            handler="accounts.newsletter_sync",
            payload={"email": "student-pii@example.com"},
            payload_hash="3" * 64,
            key_hash="4" * 64,
            available_at=timezone.now(),
        )
        mock_response = Mock()
        mock_response.status_code = 429
        mock_response.json.return_value = {
            "error": {
                "code": "validation_error",
                "fields": {
                    "type": "concurrency_limit_exceeded",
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
            self.assertTrue(ok)
            relay_backend.wait_for_async_submits(timeout=5.0)

        self.assertEqual(len(captured.records), 1)
        record = captured.records[0]
        self.assertEqual(record.getMessage(), "durable_job_submit_failed")
        self.assertEqual(getattr(record, "relay_error_code", None), "validation_error")
        self.assertEqual(getattr(record, "http_status", None), 429)
        self.assertEqual(
            getattr(record, "validation_fields", {})["type"],
            "concurrency_limit_exceeded",
        )
        rendered = formatter.format(record)
        self.assertNotIn("student-pii@example.com", rendered)
        self.assertNotIn("supersecretapikeyvalue", rendered)

        intent.refresh_from_db()
        self.assertEqual(intent.status, JobIntent.Status.PENDING)
        self.assertEqual(intent.last_error, "validation_error")
