import json
import threading
import uuid
from dataclasses import replace
from unittest.mock import MagicMock, Mock, PropertyMock, call, patch

from community_base.jobs.ingress import sign_body
from community_base.jobs.models import JobIntent
from community_base.jobs.operations import run_due
from community_base.jobs.registry import handler_definition
from community_base.jobs.runner import DEFAULT_LEASE_SECONDS, RetryableJobError
from community_base.mail.models import EmailDelivery
from django.conf import settings
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from core.db_router import READ_YOUR_OWN_WRITES_COOKIE
from core.job_handoffs import (
    WORKER_BULK_HANDLERS,
    WORKER_HANDLERS,
    poll_handoffs,
    run_ready_handoffs,
)
from core.mail_context import resolve_mail_context

SECRET = "test-webhook-secret"
TASK = "test-task"
CORRELATION = "test-correlation"


@override_settings(
    COMMUNITY_BASE={
        "JOBS_BACKEND": "relay",
        "RELAY_WEBHOOK_SECRET": SECRET,
        "MAIL_BACKEND": "memory",
        "SITE_KEY": "dtc",
    },
    RELAY_JOB_WORKER_HANDOFF=True,
)
class SignedJobsTests(TransactionTestCase):
    def make_intent(self, handler, *, payload=None, **fields):
        return JobIntent.objects.create(
            handler=handler,
            key_hash=uuid.uuid4().hex,
            payload=payload or {},
            payload_hash="synthetic",
            available_at=timezone.now(),
            **fields,
        )

    def post(self, intent, *, task=TASK, secret=SECRET):
        body = json.dumps({"intent_id": str(intent.pk)}).encode()
        timestamp = str(int(timezone.now().timestamp()))
        return self.client.post(
            reverse("cb_jobs:run"),
            body,
            content_type="application/json",
            headers={
                "X-Relay-Task-Id": task,
                "X-Relay-Correlation-Id": CORRELATION,
                "X-Relay-Timestamp": timestamp,
                "X-Relay-Signature": sign_body(body, timestamp, secret),
            },
        )

    def make_delivery(self):
        return EmailDelivery.objects.create(
            idempotency_key="test-key",
            purpose="test-purpose",
            template_key="test-purpose",
            template_version=1,
            recipient_email="learner@example.invalid",
            context_hash="synthetic",
            context_data={},
        )

    def test_mail_is_handed_off_in_at_most_five_primary_statements(self):
        delivery = self.make_delivery()
        intent = self.make_intent("cb_mail.deliver", payload={"delivery_id": str(delivery.pk)})
        with CaptureQueriesContext(connection) as captured:
            response = self.post(intent)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok", "result": "queued"})
        self.assertLessEqual(len(captured), 5)
        self.assertFalse(any("cb_mail_emaildelivery" in query["sql"] for query in captured))
        self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)
        intent.refresh_from_db()
        self.assertEqual(intent.status, JobIntent.Status.SUBMITTED)
        self.assertEqual(intent.external_id, TASK)
        self.assertEqual(intent.correlation_id, CORRELATION)
        self.assertEqual(intent.attempts, 0)

        config = {**settings.COMMUNITY_BASE, "JOBS_BACKEND": "sync"}
        with override_settings(COMMUNITY_BASE=config):
            self.assertEqual(run_due(), (1, 1))
            self.assertEqual(run_due(), (0, 0))
        intent.refresh_from_db()
        delivery.refresh_from_db()
        self.assertEqual(intent.status, JobIntent.Status.SUCCEEDED)
        self.assertEqual(intent.attempts, 1)
        self.assertEqual(delivery.state, EmailDelivery.State.PROVIDER_ACCEPTED)
        self.assertEqual(self.post(intent).json(), {"error": "replayed_task"})

    def test_heavy_handler_replay_keeps_one_durable_job(self):
        intent = self.make_intent("event_registrants.cohort_signup_events")
        for _ in range(2):
            with CaptureQueriesContext(connection) as captured:
                response = self.post(intent)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["result"], "queued")
            self.assertLessEqual(len(captured), 5)
        self.assertEqual(JobIntent.objects.count(), 1)
        intent.refresh_from_db()
        self.assertEqual(intent.attempts, 0)
        self.assertIsNone(intent.lease_token)

        other = self.make_intent("event_registrants.cohort_signup_events")
        self.assertEqual(self.post(other).json(), {"error": "replayed_task"})
        self.assertEqual(
            self.post(intent, task="different-task").json(), {"error": "intent_already_submitted"}
        )

    def test_known_binding_on_standby_needs_no_primary(self):
        intent = self.make_intent(
            "cb_mail.deliver",
            status=JobIntent.Status.SUBMITTED,
            external_id=TASK,
            correlation_id=CORRELATION,
        )
        query = JobIntent.objects.using("default")
        with (
            patch("core.jobs_ingress.connections", {"default": connection, "replica": object()}),
            patch.object(JobIntent.objects, "using", return_value=query) as using,
            CaptureQueriesContext(connection) as captured,
        ):
            response = self.post(intent)
        using.assert_called_once_with("replica")
        self.assertEqual(response.json()["result"], "queued")
        self.assertEqual(response.wsgi_request.META["dtc.job_handler"], "cb_mail.deliver")
        # The test points the replica queryset at the test database. There is
        # one read on that queryset and no primary binding or claim SQL.
        self.assertEqual(len(captured), 1)

    def test_callback_does_not_overwrite_a_concurrent_submission(self):
        intent = self.make_intent("cb_mail.deliver")
        definition = handler_definition(intent.handler)

        def bind_in_submitter(_handler):
            JobIntent.objects.filter(pk=intent.pk).update(
                external_id="already-submitted", status=JobIntent.Status.SUBMITTED
            )
            return definition

        with patch("core.jobs_ingress.handler_definition", side_effect=bind_in_submitter):
            response = self.post(intent)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.post(intent).json(), {"error": "intent_already_submitted"})

    def test_priority_poll_claims_only_bound_ready_handoffs(self):
        bound = [
            self.make_intent(
                handler, external_id=f"scan-{index}", status=JobIntent.Status.SUBMITTED
            )
            for index, handler in enumerate(sorted(WORKER_HANDLERS))
        ]
        self.make_intent("cb_mail.deliver")
        self.make_intent("system.noop", external_id="unrelated-task")
        stop = threading.Event()
        with patch("core.job_handoffs.run_intent") as run:
            run_ready_handoffs(stop, using="default")
            run.assert_has_calls(
                [call(intent.pk, worker_id="relay-handoff") for intent in bound], any_order=True
            )
            stop.set()
            run_ready_handoffs(stop, using="default")
        self.assertEqual(run.call_count, len(bound))

    def test_priority_poll_respects_the_worker_retry_window(self):
        delivery = self.make_delivery()
        intent = self.make_intent("cb_mail.deliver", payload={"delivery_id": str(delivery.pk)})
        self.assertEqual(self.post(intent).json()["result"], "queued")
        stop = threading.Event()
        with patch(
            "community_base.mail.backends.memory.deliver",
            side_effect=[RetryableJobError("mail_unavailable"), None],
        ) as send:
            run_ready_handoffs(stop, using="default")
            intent.refresh_from_db()
            self.assertEqual(intent.status, JobIntent.Status.FAILED)
            self.assertEqual(intent.attempts, 1)
            run_ready_handoffs(stop, using="default")
            self.assertEqual(send.call_count, 1)
            JobIntent.objects.filter(pk=intent.pk).update(available_at=timezone.now())
            run_ready_handoffs(stop, using="default")
        intent.refresh_from_db()
        self.assertEqual(intent.status, JobIntent.Status.SUCCEEDED)
        self.assertEqual(intent.attempts, 2)

    def test_every_handoff_handler_is_registered_and_meets_the_callback_budget(self):
        self.assertLessEqual(
            {
                "accounts.course_interest_contacts",
                "accounts.newsletter_confirm_mail",
                "accounts.newsletter_consent_checked_contacts",
                "accounts.newsletter_consent_contacts",
                "accounts.newsletter_opt_out_contacts",
                "courses.homework-submission-confirmation",
                "courses.registration_contacts",
                "event_registrants.newsletter_contacts",
                "event_registrants.registration_confirmed",
                "event_registrants.seat_verification",
            },
            WORKER_HANDLERS,
        )
        for index, handler in enumerate(sorted(WORKER_HANDLERS)):
            with self.subTest(handler=handler):
                self.assertFalse(handler_definition(handler).chunked)
                intent = self.make_intent(handler)
                with CaptureQueriesContext(connection) as captured:
                    response = self.post(intent, task=f"test-task-{index}")
                self.assertEqual(response.json(), {"status": "ok", "result": "queued"})
                self.assertEqual(response.wsgi_request.META["dtc.job_handler"], handler)
                self.assertLessEqual(len(captured), 5)

    def test_bulk_relay_submissions_never_run_inside_the_callback(self):
        # One request hands a cohort's score mails or reminders to Relay and
        # outlasts Relay's 30 s callback wait (2026-12-18: 281 members, 32 s).
        self.assertEqual(
            WORKER_BULK_HANDLERS,
            {"coursework.deadline_action", "coursework.deadline_reminder"},
        )
        self.assertFalse(WORKER_BULK_HANDLERS & WORKER_HANDLERS)
        for index, handler in enumerate(sorted(WORKER_BULK_HANDLERS)):
            with self.subTest(handler=handler):
                self.assertFalse(handler_definition(handler).chunked)
                intent = self.make_intent(handler)
                with (
                    patch("core.jobs_ingress.run_intent") as inline,
                    patch("community_base.jobs.ingress.run_intent") as package_inline,
                ):
                    response = self.post(intent, task=f"bulk-task-{index}")
                    replay = self.post(intent, task=f"bulk-task-{index}")
                self.assertEqual(response.json(), {"status": "ok", "result": "queued"})
                self.assertEqual(replay.json(), {"status": "ok", "result": "queued"})
                inline.assert_not_called()
                package_inline.assert_not_called()
                intent.refresh_from_db()
                # Bound to the Relay task and still claimable by the worker.
                self.assertEqual(intent.external_id, f"bulk-task-{index}")
                self.assertEqual(intent.status, JobIntent.Status.SUBMITTED)
                self.assertEqual(intent.attempts, 0)

    def test_the_worker_loop_runs_a_bulk_submission_the_callback_queued(self):
        from community_base.jobs.operations import run_due

        intent = self.make_intent("coursework.deadline_reminder")
        self.assertEqual(self.post(intent).json()["result"], "queued")
        stop = threading.Event()
        with patch("core.job_handoffs.run_intent") as mail_poller:
            run_ready_handoffs(stop, using="default")
        # The serial registration-mail poller leaves a bulk batch alone.
        mail_poller.assert_not_called()
        ran = []
        definition = replace(
            handler_definition(intent.handler),
            callback=lambda context, payload: ran.append(context.job_id),
        )
        worker = {
            "JOBS_BACKEND": "sync",
            "JOBS_PARALLEL_HANDLERS": tuple(sorted(WORKER_BULK_HANDLERS)),
            "MAIL_BACKEND": "memory",
            "SITE_KEY": "dtc",
        }
        # What ``jobs_worker`` calls every ten seconds under the worker settings.
        with (
            override_settings(COMMUNITY_BASE=worker),
            patch("community_base.jobs.runner.handler_definition", return_value=definition),
        ):
            run_due(limit=100)
        intent.refresh_from_db()
        self.assertEqual(ran, [intent.pk])
        self.assertEqual(intent.status, JobIntent.Status.SUCCEEDED)
        self.assertEqual(intent.attempts, 1)

    def test_a_failed_bulk_submission_is_retried_by_the_worker_not_left_queued(self):
        from community_base.jobs.operations import run_due

        intent = self.make_intent("coursework.deadline_action")
        self.assertEqual(self.post(intent).json()["result"], "queued")
        outcomes = iter([RuntimeError("relay read timeout"), None])

        def callback(context, payload):
            outcome = next(outcomes)
            if outcome is not None:
                raise outcome

        definition = replace(handler_definition(intent.handler), callback=callback)
        worker = {"JOBS_BACKEND": "sync", "MAIL_BACKEND": "memory", "SITE_KEY": "dtc"}
        with (
            override_settings(COMMUNITY_BASE=worker),
            patch("community_base.jobs.runner.handler_definition", return_value=definition),
        ):
            run_due(limit=100)
            intent.refresh_from_db()
            self.assertEqual(intent.status, JobIntent.Status.FAILED)
            self.assertGreater(intent.available_at, timezone.now())
            JobIntent.objects.filter(pk=intent.pk).update(available_at=timezone.now())
            run_due(limit=100)
        intent.refresh_from_db()
        self.assertEqual(intent.status, JobIntent.Status.SUCCEEDED)
        self.assertEqual(intent.attempts, 2)

    @override_settings(RELAY_JOB_WORKER_HANDOFF=False)
    def test_relay_without_a_worker_still_runs_callback_inline(self):
        intent = self.make_intent("cb_mail.deliver")
        with patch("community_base.jobs.ingress.run_intent", return_value="succeeded") as run:
            response = self.post(intent)
        self.assertEqual(response.json(), {"status": "ok", "result": "succeeded"})
        run.assert_called_once_with(intent.pk, worker_id=f"relay:{TASK}")

    def test_chunked_callback_retains_its_relay_lease_response(self):
        intent = self.make_intent("cb_mail.deliver")
        definition = replace(handler_definition(intent.handler), chunked=True)
        with (
            patch("core.jobs_ingress.handler_definition", return_value=definition),
            patch("core.jobs_ingress.run_intent", return_value="accepted") as run,
        ):
            response = self.post(intent)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(
            response.json(), {"status": "accepted", "lease_seconds": DEFAULT_LEASE_SECONDS}
        )
        run.assert_called_once_with(intent.pk, worker_id=f"relay:{TASK}")

    def test_signature_is_checked_before_reading_any_intent(self):
        intent = self.make_intent("cb_mail.deliver")
        with self.assertNumQueries(0):
            response = self.post(intent, secret="wrong-secret")
        self.assertEqual(response.status_code, 401)

    def test_inline_noop_still_executes_for_deploy_selftest(self):
        intent = self.make_intent("system.noop")
        response = self.post(intent)
        self.assertEqual(response.json(), {"status": "ok", "result": "succeeded"})
        intent.refresh_from_db()
        self.assertEqual(intent.status, JobIntent.Status.SUCCEEDED)


class WorkerHandoffTests(SimpleTestCase):
    def test_worker_periodically_checks_primary_despite_available_standby(self):
        stop = threading.Event()
        connections = MagicMock()
        connections.__contains__.return_value = True
        with (
            patch("core.job_handoffs.connections", connections),
            patch("core.job_handoffs.close_old_connections"),
            patch("core.job_handoffs.monotonic", side_effect=[100, 105, 160]),
            patch("core.job_handoffs.run_ready_handoffs") as scan,
            patch.object(stop, "is_set", side_effect=[False, False, False, True]),
            patch.object(stop, "wait"),
        ):
            poll_handoffs(stop)

        self.assertEqual(
            scan.call_args_list,
            [call(stop, using="default"), call(stop, using="replica"), call(stop, using="default")],
        )


class MailContextTests(SimpleTestCase):
    def test_explicit_context_avoids_fetching_recipient_for_verification_mail(self):
        delivery = Mock(purpose="course-registration-confirmation")
        recipient = PropertyMock(side_effect=AssertionError("recipient already named"))
        with patch.object(type(delivery), "recipient_user", recipient, create=True):
            context = resolve_mail_context(
                delivery=delivery,
                context={
                    "user_name": "  Ada  ",
                    "site_name": "DTC",
                    "site_url": "https://dtc.invalid",
                },
            )
        self.assertEqual(context["user_name"], "Ada")
        recipient.assert_not_called()
