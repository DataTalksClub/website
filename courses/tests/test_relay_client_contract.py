import ast
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from courses.models import Announcement, Cohort, Course, Enrollment


class RelayClientContractTest(TestCase):
    def test_no_bulk_loop_calling_transactional_or_package_send(self):
        root = Path(__file__).resolve().parents[2]
        for rel in (
            "courses/services/launch_transport.py",
            "courses/management/commands/send_deadline_reminders.py",
            "courses/services/deadline_reminders.py",
            "courses/package_notifications.py",
        ):
            tree = ast.parse((root / rel).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, (ast.For, ast.AsyncFor)):
                    body_src = ast.unparse(node)
                    self.assertNotIn("send_package_mail", body_src, msg=rel)
                    self.assertNotIn("send_deadline_reminder_mail", body_src, msg=rel)
                    self.assertNotIn("/api/transactional/send", body_src, msg=rel)
                    self.assertNotIn("community_base.mail", body_src, msg=rel)

    @override_settings(
        COURSE_ANNOUNCEMENTS_ENABLED=True,
        ENVIRONMENT="production",
    )
    def test_launch_transport_submits_campaign_in_one_request(self):
        from courses.services.launch_transport import submit_email

        user1 = get_user_model().objects.create_user(
            username="u1", email="u1@example.com", password="x"
        )
        user2 = get_user_model().objects.create_user(
            username="u2", email="u2@example.com", password="x"
        )
        course = Course.objects.create(slug="ml", title="ML")
        cohort = Cohort.objects.create(course=course, slug="ml-2026", title="ML 2026")
        Enrollment.objects.create(course=cohort, student=user1)
        Enrollment.objects.create(course=cohort, student=user2)
        announcement = Announcement.objects.create(
            cohort=cohort,
            channel="email",
            status="dispatching",
        )

        with (
            patch(
                "courses.services.launch_transport.preview",
                return_value={"subject": "Welcome", "body": "Hello"},
            ),
            patch("courses.services.launch_transport.submit_campaign") as mock_submit,
        ):
            submit_email(announcement)

        mock_submit.assert_called_once()
        kwargs = mock_submit.call_args.kwargs
        self.assertEqual(len(kwargs["recipients"]), 2)

    def test_course_admin_displays_relay_campaign_status(self):
        from django.contrib.auth.models import Group, Permission

        staff = get_user_model().objects.create_user(
            username="staff",
            email="staff@example.com",
            password="pass",
            is_staff=True,
            is_superuser=True,
        )
        group, _ = Group.objects.get_or_create(name="site_admin")
        staff.groups.add(group)
        studio_perm = Permission.objects.get(
            content_type__app_label="core", codename="access_studio"
        )
        staff.user_permissions.add(studio_perm)
        self.client.force_login(staff)
        course = Course.objects.create(slug="de", title="DE")
        cohort = Cohort.objects.create(course=course, slug="de-2026", title="DE 2026")
        announcement = Announcement.objects.create(
            cohort=cohort,
            channel="email",
            status="submitted",
        )
        relay_status = {
            "external_key": f"announcement-{announcement.pk}",
            "status": "sending",
            "recipient_count": 50,
            "sent_count": 30,
            "delivered_count": 28,
            "pending_count": 20,
            "skipped_count": 0,
        }
        with patch(
            "course_management.relay_campaigns.get_campaign_status",
            return_value=relay_status,
        ):
            response = self.client.get(
                reverse(
                    "studio_courses_course",
                    kwargs={"course_slug": cohort.slug},
                )
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "data-relay-campaign-status")
        self.assertContains(response, "Sent: 30")
        self.assertContains(response, "Delivered: 28")
        self.assertContains(response, "Pending: 20")


class _RecordingSession:
    def __init__(self):
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))

        class _Response:
            status_code = 202
            content = b"{}"

            @staticmethod
            def json():
                return {"created_count": len((kwargs["json"] or {}).get("members", []))}

        return _Response()


@override_settings(
    COMMUNITY_BASE={
        "RELAY_BASE_URL": "https://relay.example.invalid",
        "RELAY_API_KEY": "test-key",
        "RELAY_AUDIENCE": "datatalksclub",
        "RELAY_CLIENT": "dtc-website",
        "SITE_KEY": "dtc",
    }
)
class TransientListSubmitTest(TestCase):
    """A cohort-sized list is one request that is given time to finish."""

    def _submit(self, session, members):
        from course_management.relay_campaigns import submit_transient_list

        return submit_transient_list(
            list_key="homework-score-ml-hw1",
            name="Homework score",
            template_key="homework-score-notification",
            idempotency_key="homework-score:ml:hw1",
            members=members,
            session=session,
        )

    def test_a_large_list_is_one_request_with_the_bulk_timeout(self):
        from course_management import relay_campaigns

        members = [
            {"source_object_key": f"submission-{index}", "email": f"u{index}@example.invalid"}
            for index in range(406)
        ]
        session = _RecordingSession()

        receipt = self._submit(session, members)

        self.assertEqual(receipt, {"created_count": 406})
        self.assertEqual(len(session.calls), 1)
        method, url, kwargs = session.calls[0]
        self.assertEqual(method, "POST")
        self.assertTrue(url.endswith("/api/transient-recipient-lists/transactional-send"))
        self.assertEqual(len(kwargs["json"]["members"]), 406)
        self.assertEqual(kwargs["json"]["idempotency_key"], "homework-score:ml:hw1")
        self.assertEqual(kwargs["timeout"], relay_campaigns.TRANSIENT_SUBMIT_TIMEOUT_SECONDS)
        # Relay needs about 0.1 s per member; the default wait covers ~270.
        self.assertGreaterEqual(relay_campaigns.TRANSIENT_SUBMIT_TIMEOUT_SECONDS, 120)

    def test_status_reads_keep_the_short_default_timeout(self):
        from course_management import relay_campaigns

        session = _RecordingSession()
        relay_campaigns.get_transient_batch("homework-score:ml:hw1", session=session)

        self.assertEqual(session.calls[0][2]["timeout"], relay_campaigns.DEFAULT_TIMEOUT_SECONDS)

    def test_cloudfront_504_recovers_via_batch_readback_without_reposting(self):
        import json
        import tempfile
        from datetime import timedelta

        from community_base.jobs.models import JobIntent
        from community_base.kernel.context import context_scope
        from django.utils import timezone

        from core.models import RelayRequestFailure
        from course_management import relay_campaigns

        members = [
            {"source_object_key": f"learner-{index}", "email": f"u{index}@example.invalid"}
            for index in range(4)
        ]
        responses = [
            # 1. POST cut off at 30 s by CloudFront while Relay is still committing.
            (504, b"<html>504 Gateway Timeout</html>", {"x-cache": "Error from cloudfront"}),
            # 2. Immediate readback: Relay outer transaction still in flight.
            (
                404,
                json.dumps(
                    {
                        "error": {
                            "code": "validation_error",
                            "fields": {"idempotency_key": "not_found"},
                        }
                    }
                ).encode(),
                {},
            ),
            # 3. Next readback poll: Relay committed all 4 messages atomically.
            (
                200,
                json.dumps(
                    {
                        "idempotency_key": "homework-score:ml:hw1",
                        "message_count": 4,
                        "status_counts": {"queued": 3, "skipped": 1},
                        "skip_reasons": {"global_unsubscribe": 1},
                        "template_keys": ["homework-score-notification"],
                        "template_versions": [5],
                        "pending_count": 3,
                    }
                ).encode(),
                {},
            ),
        ]
        calls: list[tuple[str, str]] = []

        class _GatewayTimeoutSession:
            def request(self, method, url, **_kwargs):
                calls.append((method, url))
                status, body, resp_headers = responses.pop(0)

                class _Resp:
                    status_code = status
                    content = body
                    text = body.decode()
                    headers = resp_headers

                    @staticmethod
                    def json():
                        return json.loads(body.decode())

                return _Resp()

        now = timezone.now()
        early_expiry = now + timedelta(seconds=20)
        intent = JobIntent.objects.create(
            handler="coursework.deadline_reminder",
            key_hash="cf-504-readback-key",
            payload={},
            payload_hash="cf-504-readback-payload",
            status=JobIntent.Status.RUNNING,
            attempts=1,
            available_at=now,
            lease_token="11111111-1111-1111-1111-111111111111",
            lease_expires_at=early_expiry,
        )
        scratch = Path(__file__).resolve().parents[2] / ".tmp"
        scratch.mkdir(exist_ok=True)
        with (
            tempfile.TemporaryDirectory(dir=scratch) as tmp,
            patch.object(relay_campaigns, "_sleep", return_value=None) as sleep_mock,
        ):
            heartbeat = Path(tmp) / "heartbeat"
            heartbeat.touch()
            old_mtime = heartbeat.stat().st_mtime - 60
            import os

            os.utime(heartbeat, (old_mtime, old_mtime))
            with (
                patch("core.worker_healthcheck.HEARTBEAT_FILE", heartbeat),
                context_scope(job_id=str(intent.id)),
            ):
                receipt = self._submit(_GatewayTimeoutSession(), members)
            self.assertGreater(heartbeat.stat().st_mtime, old_mtime)

        sleep_mock.assert_called_once_with(relay_campaigns.TRANSIENT_READBACK_POLL_SECONDS)
        # Exactly one POST (no blind retry into our own Contact locks), followed by GET readbacks.
        self.assertEqual([method for method, _ in calls], ["POST", "GET", "GET"])
        self.assertEqual(receipt["idempotency_key"], "homework-score:ml:hw1")
        self.assertEqual(receipt["template_key"], "homework-score-notification")
        self.assertEqual(receipt["template_version"], 5)
        self.assertEqual(receipt["created_count"], 4)
        self.assertEqual(receipt["enqueued_count"], 3)
        self.assertEqual(receipt["skipped_count"], 1)
        self.assertEqual(
            receipt["transient_recipient_list"],
            {
                "key": "homework-score-ml-hw1",
                "name": "Homework score",
                "member_count": 4,
                "active_member_count": 4,
            },
        )
        intent.refresh_from_db()
        assert intent.lease_expires_at is not None
        self.assertGreater(intent.lease_expires_at, early_expiry)
        self.assertEqual(RelayRequestFailure.objects.count(), 0)

    def test_relay_statement_timeout_504_is_not_polled_and_records_failure(self):
        import json

        from core.models import RelayRequestFailure
        from course_management import relay_campaigns

        body = json.dumps(
            {
                "error": {
                    "code": "database_statement_timeout",
                    "message": "A database statement exceeded the web statement timeout.",
                }
            }
        ).encode()
        calls: list[str] = []

        class _StatementTimeoutSession:
            def request(self, method, _url, **_kwargs):
                calls.append(method)

                class _Resp:
                    status_code = 504
                    content = body
                    text = body.decode()
                    headers: dict[str, str] = {}

                    @staticmethod
                    def json():
                        return json.loads(body.decode())

                return _Resp()

        with (
            patch.object(relay_campaigns, "_sleep", return_value=None) as sleep_mock,
            self.assertRaises(relay_campaigns.RelayTransientCampaignError) as raised,
        ):
            self._submit(
                _StatementTimeoutSession(),
                [{"source_object_key": "s-1", "email": "u1@example.invalid"}],
            )

        self.assertEqual(calls, ["POST"])
        sleep_mock.assert_not_called()
        self.assertEqual(raised.exception.code, "relay_statement_timeout")
        failure = RelayRequestFailure.objects.get(idempotency_key="homework-score:ml:hw1")
        self.assertEqual(failure.status, 504)
        self.assertEqual(failure.relay_code, "database_statement_timeout")

    def test_external_database_lock_timeout_409_retries_then_succeeds(self):
        import json

        from core.models import RelayRequestFailure
        from course_management import relay_campaigns

        lock_body = json.dumps(
            {
                "error": {
                    "code": "database_lock_timeout",
                    "message": "The request could not acquire a database lock. Please retry.",
                }
            }
        ).encode()
        not_found = json.dumps(
            {"error": {"code": "validation_error", "fields": {"idempotency_key": "not_found"}}}
        ).encode()
        ok_body = json.dumps({"created_count": 1}).encode()
        responses = [
            ("POST", 409, lock_body),
            ("GET", 404, not_found),
            ("POST", 202, ok_body),
        ]
        seen: list[str] = []

        class _LockThenOkSession:
            def request(self, method, _url, **_kwargs):
                expected_method, status, body = responses.pop(0)
                assert method == expected_method
                seen.append(method)

                class _Resp:
                    status_code = status
                    content = body
                    text = body.decode()
                    headers: dict[str, str] = {}

                    @staticmethod
                    def json():
                        return json.loads(body.decode())

                return _Resp()

        with patch.object(relay_campaigns, "_sleep", return_value=None):
            receipt = self._submit(
                _LockThenOkSession(),
                [{"source_object_key": "s-1", "email": "u1@example.invalid"}],
            )

        self.assertEqual(receipt, {"created_count": 1})
        self.assertEqual(seen, ["POST", "GET", "POST"])
        self.assertEqual(RelayRequestFailure.objects.count(), 0)
