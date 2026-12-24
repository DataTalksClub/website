"""The dead-work notice: what it reports, when, and what it never carries."""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import Mock

from community_base.jobs.models import JobIntent
from community_base.mail.models import EmailDelivery
from community_base.mail.relay import RelayMailClient, RelayMailError
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from core.dead_work import FAILURE_RETENTION, build_report, prune_failures, render
from core.models import RelayRequestFailure

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "monitors" / "dead-work-alert.sh"


def dead_mail(purpose: str, at: datetime, *, reason: str = "relay_http_error") -> EmailDelivery:
    key = f"{purpose}:{uuid.uuid4().hex}"
    delivery = EmailDelivery.objects.create(
        idempotency_key=key,
        purpose=purpose,
        template_key=purpose,
        recipient_email="learner-private@example.com",
        context_hash="0" * 64,
        context_data={"secret_link": "https://datatalks.club/confirm/private-token"},
        state=EmailDelivery.State.DEAD,
        reason_code=reason,
    )
    EmailDelivery.objects.filter(pk=delivery.pk).update(updated_at=at)
    return delivery


def dead_job(handler: str, at: datetime, *, error: str = "handler_error") -> JobIntent:
    job = JobIntent.objects.create(
        handler=handler,
        key_hash=uuid.uuid4().hex * 2,
        payload={"email": "learner-private@example.com"},
        payload_hash="1" * 64,
        status=JobIntent.Status.DEAD,
        available_at=at,
        last_error=error,
    )
    JobIntent.objects.filter(pk=job.pk).update(updated_at=at)
    return job


def unsent_mail(
    purpose: str,
    at: datetime,
    *,
    state: str,
    reason: str = "",
    handler: str = "cb_mail.deliver",
    job_status: str = "dead",
    job_error: str = "",
) -> EmailDelivery:
    """A delivery in ``state`` whose job ended (or stands) in ``job_status`` at ``at``."""

    job = JobIntent.objects.create(
        handler=handler,
        key_hash=uuid.uuid4().hex * 2,
        payload={},
        payload_hash="1" * 64,
        status=job_status,
        available_at=at,
        last_error=job_error,
    )
    JobIntent.objects.filter(pk=job.pk).update(updated_at=at)
    delivery = EmailDelivery.objects.create(
        idempotency_key=f"{purpose}:{uuid.uuid4().hex}",
        purpose=purpose,
        template_key=purpose,
        recipient_email="learner-private@example.com",
        context_hash="0" * 64,
        state=state,
        reason_code=reason,
        job=job,
    )
    EmailDelivery.objects.filter(pk=delivery.pk).update(updated_at=at)
    return delivery


class BuildReportTests(TestCase):
    def test_quiet_site_has_nothing_to_say(self):
        self.assertIsNone(build_report(NOW))
        self.assertIsNone(build_report(NOW, digest=True))

    def test_new_incident_in_the_last_hour_is_reported_with_its_stored_answer(self):
        for _ in range(3):
            delivery = dead_mail("event-registration-confirmed", NOW - timedelta(minutes=20))
            RelayRequestFailure.objects.create(
                method="POST",
                path="/api/transactional/send",
                status=400,
                error_code="relay_http_error",
                relay_code="validation_error",
                detail="context.slack_url=required",
                idempotency_key=delivery.idempotency_key,
            )
        dead_job("event_registrants.seat_verification", NOW - timedelta(minutes=5))

        report = build_report(NOW)

        assert report is not None
        self.assertFalse(report.digest)
        subject, body = render(report)
        self.assertIn("3 email deliveries, 0 jobs", subject)
        self.assertIn("     3  mail  event-registration-confirmed  relay_http_error", body)
        self.assertIn("3 x HTTP 400 validation_error context.slack_url=required", body)
        # One dead job is under the hourly threshold: the digest carries it.
        self.assertNotIn("seat_verification", body)
        self.assertNotIn("learner-private", subject + body)
        self.assertNotIn("private-token", subject + body)

    def test_below_threshold_and_outside_the_hour_are_not_an_incident(self):
        dead_mail("newsletter-confirm", NOW - timedelta(minutes=10))
        dead_mail("newsletter-confirm", NOW - timedelta(minutes=11))
        for _ in range(5):
            dead_mail("course-registered", NOW - timedelta(hours=2))
            # The current, unfinished hour belongs to the next run.
            dead_mail("course-registered", NOW + timedelta(minutes=1))
        self.assertIsNone(build_report(NOW))

    def test_incident_that_keeps_going_is_not_repeated_every_hour(self):
        for hours in range(1, 12):
            for _ in range(4):
                dead_mail("event-registration-confirmed", NOW - timedelta(hours=hours, minutes=-30))
        self.assertIsNone(build_report(NOW))

    def test_burst_above_the_previous_day_is_reported_again(self):
        for hours in range(2, 6):
            dead_mail("event-reminder", NOW - timedelta(hours=hours))
        for _ in range(9):
            dead_mail("event-reminder", NOW - timedelta(minutes=30))
        report = build_report(NOW)
        assert report is not None
        self.assertEqual(report.total, 9)

    def test_daily_digest_reports_everything_that_died_in_24_hours(self):
        digest_time = NOW.replace(hour=7)
        dead_mail("ops-alert", digest_time - timedelta(hours=20))
        dead_job("event_registrants.seat_verification", digest_time - timedelta(hours=3))
        dead_job(
            "event_registrants.send_host_reminder", digest_time, error="superseded_by_host_seat"
        )
        # The mail job dies with its delivery: one line, by purpose.
        dead_job("cb_mail.deliver", digest_time - timedelta(hours=20), error="relay_mail_rejected")
        dead_mail("course-registered", digest_time - timedelta(hours=30))

        report = build_report(digest_time)

        assert report is not None
        self.assertTrue(report.digest)
        subject, body = render(report)
        self.assertIn("1 email deliveries, 1 jobs (24h digest)", subject)
        self.assertIn("mail  ops-alert  relay_http_error", body)
        self.assertIn("1 x no stored Relay answer", body)
        self.assertIn("job  event_registrants.seat_verification  handler_error", body)
        self.assertNotIn("cb_mail.deliver", body)
        self.assertNotIn("send_host_reminder", body)
        self.assertNotIn("course-registered", body)

    def test_mail_left_unsent_by_a_dead_job_is_counted_with_the_state_it_was_left_in(self):
        digest_time = NOW.replace(hour=7)
        died = digest_time - timedelta(hours=2)
        # A Relay acknowledgement timeout: the delivery is ambiguous, its job dead.
        for _ in range(2):
            unsent_mail(
                "event-registration-confirmed",
                died,
                state="ambiguous",
                reason="relay_timeout",
                job_error="mail_delivery_ambiguous",
            )
        # A Relay outage that outlasted the retries.
        unsent_mail(
            "account-verify-email",
            died,
            state="retryable",
            reason="relay_unavailable",
            job_error="relay_mail_unavailable",
        )
        # A batch job that died before it submitted its members.
        for _ in range(3):
            unsent_mail(
                "event-launch",
                died,
                state="pending",
                handler="events.dtc_launch_mail_batch",
                job_error="relay_mail_rejected",
            )

        report = build_report(digest_time)

        assert report is not None
        subject, body = render(report)
        self.assertIn("6 email deliveries", subject)
        self.assertIn("never sent because their job died first: 6", body)
        self.assertIn(
            "     2  mail  event-registration-confirmed  relay_timeout  [left ambiguous, job dead]",
            body,
        )
        self.assertIn(
            "     1  mail  account-verify-email  relay_unavailable  [left retryable, job dead]",
            body,
        )
        self.assertIn(
            "     3  mail  event-launch  relay_mail_rejected  [left pending, job dead]", body
        )
        self.assertNotIn("learner-private", subject + body)

    def test_a_burst_of_ambiguous_mail_is_a_new_incident_within_the_hour(self):
        for _ in range(3):
            unsent_mail(
                "course-registered",
                NOW - timedelta(minutes=25),
                state="ambiguous",
                reason="relay_timeout",
                job_error="mail_delivery_ambiguous",
            )

        report = build_report(NOW)

        assert report is not None
        self.assertFalse(report.digest)
        self.assertIn("course-registered  relay_timeout  [left ambiguous", render(report)[1])

    def test_mail_whose_job_is_still_alive_or_that_was_sent_later_is_not_reported(self):
        digest_time = NOW.replace(hour=7)
        died = digest_time - timedelta(hours=2)
        # Still retrying: the job is not dead.
        unsent_mail("course-registered", died, state="retryable", job_status="failed")
        # Waiting for its first attempt.
        unsent_mail("course-registered", died, state="pending", job_status="pending")
        # Ambiguous at first, then Relay's callback reported the send.
        unsent_mail("course-registered", died, state="provider_accepted")

        self.assertIsNone(build_report(digest_time))

    def test_a_failed_worker_step_is_reported_with_its_stored_error(self):
        from core.worker_steps import record_step_failure

        digest_time = NOW.replace(hour=7)
        try:
            raise LookupError("no handler named events.gone for learner-private@example.com")
        except LookupError as error:
            record_step_failure(
                "schedule-dispatch",
                error,
                schedule="events.gone.every_minute",
                now=digest_time - timedelta(hours=1),
            )
        JobIntent.objects.filter(handler="worker.schedule-dispatch").update(
            updated_at=digest_time - timedelta(hours=1)
        )

        report = build_report(digest_time)

        assert report is not None
        subject, body = render(report)
        self.assertIn("0 email deliveries, 1 jobs", subject)
        self.assertIn("     1  job  worker.schedule-dispatch  LookupError", body)
        self.assertIn(
            "1 x events.gone.every_minute: no handler named events.gone for [address]", body
        )
        self.assertNotIn("learner-private", body)

    def test_old_stored_answers_are_pruned(self):
        old = RelayRequestFailure.objects.create(method="POST", path="/x", status=403)
        RelayRequestFailure.objects.filter(pk=old.pk).update(
            created_at=NOW - FAILURE_RETENTION - timedelta(days=1)
        )
        kept = RelayRequestFailure.objects.create(method="POST", path="/x", status=403)
        RelayRequestFailure.objects.filter(pk=kept.pk).update(created_at=NOW - timedelta(days=2))
        self.assertEqual(prune_failures(NOW), 1)
        self.assertEqual(list(RelayRequestFailure.objects.values_list("pk", flat=True)), [kept.pk])


class CommandTests(TestCase):
    def run_command(self, *args: str) -> str:
        out = StringIO()
        call_command("dead_work_alert", *args, stdout=out)
        return out.getvalue()

    def test_prints_nothing_when_no_notice_is_due(self):
        self.assertEqual(self.run_command("--now", "2026-12-18T12:05:00"), "")

    def test_prints_subject_blank_line_and_body(self):
        for _ in range(3):
            dead_mail("onboarding-verify", NOW - timedelta(minutes=30))
        lines = self.run_command("--now", "2026-12-18T12:05:00+00:00").splitlines()
        self.assertTrue(lines[0].startswith("[datatalks.club] dead work: 3 email deliveries"))
        self.assertEqual(lines[1], "")
        self.assertIn("Window: 2026-12-18 11:00 to 2026-12-18 12:00 UTC", lines[2])

    def test_digest_flag_and_drill(self):
        dead_mail("onboarding-verify", NOW - timedelta(hours=10))
        self.assertIn("24h digest", self.run_command("--now", "2026-12-18T12:05:00", "--digest"))
        drill = self.run_command("--drill")
        self.assertIn("DRILL", drill.splitlines()[0])


class StoredRelayAnswerTests(TestCase):
    """`core.relay_diagnostics` keeps the answer behind a failed Relay request."""

    def client_answering(self, response) -> RelayMailClient:
        transport = Mock()
        transport.request.return_value = response
        return RelayMailClient(
            "https://relay.example.invalid",
            "relay_pub123_supersecretapikeyvalue",
            transport=transport,
        )

    def send(self, client: RelayMailClient) -> RelayMailError:
        payload = {
            "email": "learner-private@example.com",
            "idempotency_key": "cohort-signup-event-confirmed:198303",
            "context": {"event_title": "Private title"},
        }
        with (
            self.assertRaises(RelayMailError) as raised,
            self.assertLogs("core.relay_diagnostics", level="WARNING") as logs,
        ):
            client._request("POST", "/api/transactional/send", payload, expected={200, 202})
        self.assertEqual(logs.records[0].getMessage(), "relay_request_failed")
        return raised.exception

    def test_relay_validation_answer_is_kept_by_idempotency_key(self):
        response = Mock(status_code=400, text="")
        response.json.return_value = {
            "error": {"code": "validation_error", "fields": {"context.slack_url": "required"}},
            "message": {"email": "learner-private@example.com"},
        }

        error = self.send(self.client_answering(response))

        self.assertEqual(error.code, "relay_http_error")
        row = RelayRequestFailure.objects.get()
        self.assertEqual(
            (row.method, row.path, row.status, row.error_code, row.relay_code, row.detail),
            (
                "POST",
                "/api/transactional/send",
                400,
                "relay_http_error",
                "validation_error",
                "context.slack_url=required",
            ),
        )
        self.assertEqual(row.idempotency_key, "cohort-signup-event-confirmed:198303")

    def test_edge_block_keeps_status_and_a_clean_body_excerpt(self):
        response = Mock(
            status_code=403,
            text=(
                "<html><head><title>403 Forbidden</title></head><body>Request blocked for"
                " learner-private@example.com. Authorization: Bearer supersecretbearertoken"
                "</body></html>"
            ),
            headers={"x-cache": "Error from cloudfront"},
        )
        response.json.side_effect = ValueError("not json")

        self.send(self.client_answering(response))

        row = RelayRequestFailure.objects.get()
        self.assertEqual(row.status, 403)
        self.assertEqual(row.relay_code, "")
        self.assertTrue(row.detail.startswith("[Error from cloudfront] 403 Forbidden"))
        self.assertNotIn("<", row.detail)
        self.assertNotIn("learner-private", row.detail)
        self.assertNotIn("supersecretbearertoken", row.detail)
        self.assertNotIn("supersecretapikeyvalue", row.detail)

    def test_json_answer_without_fields_keeps_no_body(self):
        response = Mock(
            status_code=409, text='{"message": {"email": "learner-private@example.com"}}'
        )
        response.json.return_value = {"message": {"email": "learner-private@example.com"}}

        self.send(self.client_answering(response))

        row = RelayRequestFailure.objects.get()
        self.assertEqual((row.status, row.detail), (409, ""))

    def test_timeout_is_kept_without_a_status(self):
        import requests

        transport = Mock()
        transport.request.side_effect = requests.Timeout("slow")
        client = RelayMailClient(
            "https://relay.example.invalid",
            "relay_pub123_supersecretapikeyvalue",
            transport=transport,
        )

        error = self.send(client)

        self.assertEqual(error.code, "relay_ack_unknown")
        row = RelayRequestFailure.objects.get()
        self.assertEqual((row.status, row.error_code), (None, "relay_ack_unknown"))

    def test_successful_request_stores_nothing(self):
        response = Mock(status_code=200, text="{}")
        response.json.return_value = {"ok": True}
        client = self.client_answering(response)
        self.assertEqual(client._request("GET", "/api/x", expected={200}), {"ok": True})
        self.assertFalse(RelayRequestFailure.objects.exists())


class HostScriptTests(SimpleTestCase):
    """`deploy/monitors/dead-work-alert.sh` with a stand-in `docker`; nothing is sent."""

    def run_script(self, docker_body: str, *args: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "bin" / "docker"
            fake.parent.mkdir()
            fake.write_text("#!/bin/sh\n" + docker_body)
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            env = {
                "PATH": f"{fake.parent}:{os.environ['PATH']}",
                "DRY_RUN": "1",
                "STATE_DIR": str(Path(tmp) / "state"),
            }
            return subprocess.run(
                ["sh", str(SCRIPT), *args], env=env, capture_output=True, text=True, check=False
            )

    def test_notice_becomes_a_mail_to_the_ops_mailbox_from_the_alerts_sender(self):
        result = self.run_script(
            'if [ "$1" = ps ]; then echo worker-abc; exit 0; fi\n'
            'printf "[datatalks.club] dead work: 3 email deliveries, 0 jobs"\n'
            'printf " (new in the last hour)\\n\\nWindow: x\\n"\n'
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("From: DTC Alerts <alerts@dtcdev.click>\n", result.stdout)
        self.assertIn("To: dev@dtcdev.click\n", result.stdout)
        self.assertIn("Subject: [datatalks.club] dead work: 3 email deliveries", result.stdout)
        self.assertIn("\n\nWindow: x\n", result.stdout)

    def test_empty_answer_sends_nothing(self):
        result = self.run_script('if [ "$1" = ps ]; then echo worker-abc; fi\nexit 0\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Subject:", result.stdout)
        self.assertIn("nothing to report", result.stdout)

    def test_failing_check_is_mailed_instead_of_staying_silent(self):
        result = self.run_script('if [ "$1" = ps ]; then echo worker-abc; exit 0; fi\nexit 1\n')
        self.assertEqual(result.returncode, 1)
        self.assertIn("Subject: [datatalks.club] dead work: the check itself failed", result.stdout)

    def test_missing_worker_container_is_mailed(self):
        result = self.run_script("exit 0\n")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no running worker container", result.stdout)
