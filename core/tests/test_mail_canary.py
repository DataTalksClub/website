"""The hourly large-payload mail canary: one real send, Relay's answer, a verdict."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import requests
from community_base.jobs.models import JobIntent
from community_base.jobs.registry import JobContext, registered_schedules
from community_base.mail.models import EmailDelivery
from community_base.testing import FakeResponse
from django.conf import settings
from django.core.cache import cache
from django.test import TestCase, override_settings

from core import mail_canary
from core.mail_canary import (
    MAIL_CANARY_SCHEDULE,
    PURPOSE,
    REPORT_CACHE_KEY,
    STALE_AFTER,
    CanaryReport,
    check,
    current_report,
    publish_canary_report,
    run_mail_canary,
)

#: In the past on purpose: a row the test just created is never "settled"
#: until the test ages it, whatever the wall clock says.
NOW = datetime(2026, 1, 19, 3, 5, tzinfo=UTC)
TRANSPORT = "community_base.mail.relay.RequestsTransport.request"
RELAY = {
    **settings.COMMUNITY_BASE,
    "MAIL_BACKEND": "relay",
    "RELAY_BASE_URL": "https://relay.invalid",
    "RELAY_API_KEY": "relay-test-key",
}


class FakeEdge:
    """A scripted Relay edge: answers the send and the message readback."""

    def __init__(self) -> None:
        self.send_status = 202
        self.send_error: Exception | None = None
        self.relay_status = "delivered"
        self.sends: list[dict[str, Any]] = []
        self.reads = 0

    def __call__(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        if url.endswith("/api/transactional/messages"):
            self.reads += 1
            rows = [
                {
                    "id": f"m-{index}",
                    "client_reference": send["idempotency_key"],
                    "status": self.relay_status,
                    "template_key": send["template_key"],
                    "template_version": send["template_version"],
                    "reason_code": "",
                    "updated_at": "2026-12-19T03:05:40Z",
                }
                for index, send in enumerate(self.sends)
            ]
            return FakeResponse(200, {"messages": rows})
        assert method == "POST" and url.endswith("/api/transactional/send"), (method, url)
        if self.send_error is not None:
            raise self.send_error
        payload = kwargs["json"]
        if self.send_status != 202:
            # The edge answers with an HTML error page, not a JSON document.
            return FakeResponse(self.send_status, ValueError("not json"))
        self.sends.append(payload)
        return FakeResponse(
            202,
            {
                "message": {
                    "id": f"m-{len(self.sends)}",
                    "status": "queued",
                    "template_version": payload["template_version"],
                    "idempotency_key": payload["idempotency_key"],
                    "template_key": payload["template_key"],
                },
                "idempotent_replay": False,
            },
        )


@override_settings(MAIL_CANARY_ENABLED=True, COMMUNITY_BASE=RELAY)
class MailCanaryTests(TestCase):
    def setUp(self) -> None:
        cache.delete(REPORT_CACHE_KEY)
        self.addCleanup(cache.delete, REPORT_CACHE_KEY)
        self.edge = FakeEdge()
        self.request = self.enterContext(patch(TRANSPORT, side_effect=self.edge))

    def age_canaries(self, minutes: int) -> None:
        EmailDelivery.objects.filter(purpose=PURPOSE).update(
            created_at=NOW - timedelta(minutes=minutes)
        )

    def test_success_sends_one_large_message_to_the_ops_mailbox(self) -> None:
        report = check(NOW)

        self.assertEqual((report.status, report.canary), ("ok", "2026011903"))
        self.assertEqual(report.delivery_state, "provider_accepted")
        (payload,) = self.edge.sends
        self.assertGreater(len(json.dumps(payload).encode()), 16 * 1024)
        self.assertEqual(payload["email"], settings.OPS_ALERT_EMAIL)
        self.assertEqual(payload["template_key"], "ops-mail-canary")
        self.assertEqual(payload["idempotency_key"], "ops-mail-canary:2026011903")
        self.assertEqual(payload["from_email"], settings.OPS_ALERT_RELAY_SENDER_ID)
        delivery = EmailDelivery.objects.get(purpose=PURPOSE)
        self.assertEqual(delivery.external_message_id, "m-1")
        # The handler submits the delivery itself: no second sender is queued.
        self.assertFalse(JobIntent.objects.filter(handler="cb_mail.deliver").exists())

    def test_a_second_run_in_the_hour_sends_nothing_and_a_new_hour_sends_again(self) -> None:
        check(NOW)
        check(NOW + timedelta(minutes=30))
        self.assertEqual(len(self.edge.sends), 1)

        check(NOW + timedelta(hours=1))
        self.assertEqual(
            [send["idempotency_key"] for send in self.edge.sends],
            ["ops-mail-canary:2026011903", "ops-mail-canary:2026011904"],
        )

    def test_edge_403_is_reported_with_its_status_and_resent_under_the_same_key(self) -> None:
        self.edge.send_status = 403

        report = check(NOW)

        self.assertEqual(
            (report.status, report.stage, report.http_status, report.reason),
            ("failing", "send", 403, "relay_http_error"),
        )
        # community-base 0.5.60: an edge answer that is not Relay's JSON is
        # retried, not taken as Relay's refusal.
        self.assertEqual(report.delivery_state, "retryable")

        # The half-hour run tries the same canary again once the edge is fixed.
        self.edge.send_status = 202
        report = check(NOW + timedelta(minutes=30))
        self.assertEqual((report.status, report.delivery_state), ("ok", "provider_accepted"))
        self.assertEqual(
            [send["idempotency_key"] for send in self.edge.sends], ["ops-mail-canary:2026011903"]
        )
        self.assertEqual(EmailDelivery.objects.filter(purpose=PURPOSE).count(), 1)

    def test_timeout_is_reported_as_an_unknown_acknowledgement(self) -> None:
        self.edge.send_error = requests.Timeout("timed out")

        report = check(NOW)

        self.assertEqual(
            (report.status, report.stage, report.http_status, report.reason),
            ("failing", "send", None, "relay_ack_unknown"),
        )
        self.assertEqual(report.delivery_state, "ambiguous")

    def test_unreachable_relay_is_reported(self) -> None:
        self.edge.send_error = requests.ConnectionError("refused")

        report = check(NOW)

        self.assertEqual((report.status, report.reason), ("failing", "relay_unavailable"))

    def test_readback_requires_delivered_after_the_deadline(self) -> None:
        check(NOW)
        self.age_canaries(30)

        report = check(NOW)
        self.assertEqual(
            (report.status, report.relay_status, report.read_back_canary),
            ("ok", "delivered", "2026011903"),
        )

        self.edge.relay_status = "sent"
        report = check(NOW)
        self.assertEqual(
            (report.status, report.stage, report.reason, report.relay_status),
            ("failing", "delivery", "not_delivered", "sent"),
        )

        self.edge.relay_status = "bounced"
        report = check(NOW)
        self.assertEqual((report.stage, report.reason), ("delivery", "relay_status_bounced"))

    def test_readback_waits_for_the_deadline_and_skips_a_fresh_canary(self) -> None:
        check(NOW)
        self.assertEqual(self.edge.reads, 0)

        self.edge.relay_status = "sent"
        self.age_canaries(15)
        report = check(NOW)
        self.assertEqual((report.status, report.relay_status), ("ok", "sent"))

    def test_dry_run_suppression_fails_the_canary_without_a_request(self) -> None:
        with override_settings(RELAY_TRANSACTIONAL_DRY_RUN=True):
            report = check(NOW)

        self.assertEqual(
            (report.status, report.stage, report.reason),
            ("failing", "send", "transactional_dry_run"),
        )
        self.request.assert_not_called()

    def test_a_persons_address_is_never_the_recipient(self) -> None:
        with override_settings(
            MAIL_CANARY_RECIPIENT="operator@example.com",
            APPLICATION_NOTIFICATION_OPERATORS=["operator@example.com"],
        ):
            report = check(NOW)

        self.assertEqual(
            (report.status, report.stage, report.reason),
            ("failing", "config", "invalid_recipient"),
        )
        self.request.assert_not_called()
        self.assertFalse(EmailDelivery.objects.exists())

    def test_the_handler_publishes_the_report_for_the_health_endpoint(self) -> None:
        self.edge.send_status = 403
        with patch("core.mail_canary.timezone.now", return_value=NOW):
            self.assertEqual(run_mail_canary(cast(JobContext, None), {}), "failing")
            body = self.client.get("/health/mail-canary")

        self.assertEqual(body.status_code, 200)
        self.assertEqual(body["Cache-Control"], "no-store")
        document = body.json()
        self.assertEqual(
            (document["status"], document["http_status"], document["reason"]),
            ("failing", 403, "relay_http_error"),
        )
        self.assertNotIn(settings.OPS_ALERT_EMAIL, body.content.decode())

    def test_a_report_older_than_three_runs_reads_stale(self) -> None:
        publish_canary_report(CanaryReport("ok", NOW.isoformat(), "2026011903"))

        self.assertEqual(current_report(NOW + STALE_AFTER)["status"], "ok")
        stale = current_report(NOW + STALE_AFTER + timedelta(minutes=1))
        self.assertEqual((stale["status"], stale["reason"]), ("stale", "canary_job_not_running"))

    def test_without_a_cached_report_the_newest_canary_row_decides(self) -> None:
        self.assertEqual(current_report(NOW), {"status": "unknown", "reason": "no_canary_yet"})

        self.edge.send_status = 403
        check(NOW)
        self.age_canaries(5)
        failing = current_report(NOW)
        self.assertEqual(
            (failing["status"], failing["stage"], failing["reason"], failing["http_status"]),
            ("failing", "send", "relay_http_error", 403),
        )
        self.assertEqual((failing["canary"], failing["source"]), ("2026011903", "deliveries"))

        self.edge.send_status = 202
        check(NOW)
        self.age_canaries(5)
        self.assertEqual(current_report(NOW)["status"], "ok")
        self.age_canaries(200)
        self.assertEqual(current_report(NOW)["status"], "stale")

    def test_the_log_is_loud_once_when_failing_starts_and_once_on_recovery(self) -> None:
        failing = CanaryReport("failing", NOW.isoformat(), "2026011903", "send", "relay_http_error")
        ok = CanaryReport("ok", NOW.isoformat(), "2026011904")
        with self.assertLogs("core.mail_canary", level="INFO") as logs:
            publish_canary_report(failing)
            publish_canary_report(failing)
            publish_canary_report(ok)
            publish_canary_report(ok)

        self.assertEqual(
            [(record.levelname, record.getMessage()) for record in logs.records],
            [
                ("ERROR", "mail_canary_failing"),
                ("WARNING", "mail_canary_failing"),
                ("WARNING", "mail_canary_recovered"),
                ("INFO", "mail_canary_ok"),
            ],
        )


class MailCanarySwitchTests(TestCase):
    def test_off_by_default_outside_production(self) -> None:
        self.assertFalse(settings.MAIL_CANARY_ENABLED)
        with patch(TRANSPORT) as request:
            self.assertEqual(run_mail_canary(cast(JobContext, None), {}), "disabled")

        request.assert_not_called()
        self.assertFalse(EmailDelivery.objects.exists())
        self.assertEqual(self.client.get("/health/mail-canary").json(), {"status": "disabled"})

    def test_the_schedule_fires_twice_an_hour_and_the_worker_runs_it(self) -> None:
        definition = next(
            item for item in registered_schedules() if item.name == MAIL_CANARY_SCHEDULE
        )
        self.assertEqual(definition.cron, "5,35 * * * *")
        self.assertEqual(definition.handler, mail_canary.MAIL_CANARY_HANDLER)
        worker = Path(settings.BASE_DIR, "website/settings/worker.py").read_text()
        self.assertIn(f'"{MAIL_CANARY_SCHEDULE},"', worker)

    def test_staging_runs_the_production_settings_with_the_canary_switched_off(self) -> None:
        compose = Path(settings.BASE_DIR, "docker-compose.coolify.yaml").read_text()
        self.assertEqual(compose.count('MAIL_CANARY_ENABLED: "false"'), 2)

    def test_the_request_stays_above_sixteen_kilobytes(self) -> None:
        self.assertGreater(len(mail_canary.canary_padding().encode()), 20_000)
