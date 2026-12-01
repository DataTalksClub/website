"""Exercise the existing approval and worker path with synthetic destinations."""

from unittest.mock import Mock, patch

import requests
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from courses.announcement_jobs import dispatch_announcement
from courses.models import Announcement, Enrollment
from courses.services.launch_announcements import serialize_announcement
from courses.services.launch_validation import LaunchError
from courses.tests.launch_support import LaunchFixture

SLACK = "C123456789"
IMAGE = "https://example.invalid/course.jpg"


@override_settings(
    COURSE_ANNOUNCEMENTS_ENABLED=True,
    ENVIRONMENT="production",
    COURSE_SLACK_DAPIER_URL="https://dapier.example.invalid",
    COURSE_SLACK_DAPIER_TOKEN="synthetic-only",
    COURSE_TELEGRAM_BOT_TOKEN="synthetic-only",
    COURSE_TELEGRAM_DESTINATIONS={"test": "synthetic-chat"},
)
class CourseFanoutTests(LaunchFixture, TestCase):
    def draft(self, *, telegram="test", mapped=True):
        if mapped:
            self.command(
                "assignment_save",
                course_id=str(self.course.pk),
                expected_revision=1,
                slack_channel_id=SLACK,
                telegram_destination_key=telegram,
            )
        return self.command(
            "compose_fanout",
            cohort_id=str(self.cohort.pk),
            subject="Certificates are ready",
            body="Open the course site to download your certificate.",
            image_url=IMAGE,
        )

    def arm(self, draft):
        approved = self.command("approve", id=draft["id"], expected_revision=draft["revision"])
        inputs = {
            "id": draft["id"],
            "expected_revision": approved["revision"],
            "confirmed": True,
        }
        scheduled = self.command("send", send=True, key="fanout-send", **inputs)
        replay = self.command("send", send=True, key="fanout-send", **inputs)
        self.assertTrue(replay["replayed"])
        return {"announcement_id": draft["id"], "revision": scheduled["revision"]}

    def test_preview_approval_and_single_submit_per_channel(self):
        learner = get_user_model().objects.create_user(
            username="fanout-learner", email="learner@example.invalid"
        )
        Enrollment.objects.create(course=self.cohort, student=learner)
        draft = self.draft()
        self.assertEqual(
            draft["destinations"],
            {
                "email": {"cohort_id": str(self.cohort.pk), "eligible_count": 1},
                "slack": SLACK,
                "telegram": "test",
            },
        )
        with self.assertRaisesMessage(LaunchError, "Approve the current copy"):
            self.command(
                "send",
                send=True,
                id=draft["id"],
                expected_revision=draft["revision"],
                confirmed=True,
            )
        self.assertFalse(Announcement.objects.get(pk=draft["id"]).deliveries.exists())
        payload = self.arm(draft)
        slack = Mock(status_code=200)
        slack.json.return_value = {"ok": True, "channel": SLACK, "ts": "123.456"}
        telegram = Mock(status_code=200)
        telegram.json.return_value = {"ok": True, "result": {"message_id": 12}}
        with (
            patch("courses.services.launch_transport.submit_campaign") as email,
            patch("requests.post", side_effect=[slack, telegram]) as post,
        ):
            dispatch_announcement(None, payload)
            dispatch_announcement(None, payload)
        email.assert_called_once()
        self.assertEqual(email.call_args.kwargs["subject"], draft["subject"])
        self.assertEqual(email.call_args.kwargs["recipients"][0]["email"], learner.email)
        slack_call, telegram_call = post.call_args_list
        self.assertTrue(slack_call.args[0].endswith("/api/agent/slack/post"))
        self.assertEqual(slack_call.kwargs["json"]["channel"], SLACK)
        self.assertTrue(slack_call.kwargs["json"]["unfurl_media"])
        self.assertIn(IMAGE, slack_call.kwargs["json"]["text"])
        self.assertTrue(telegram_call.args[0].endswith("/sendPhoto"))
        self.assertEqual(telegram_call.kwargs["json"]["photo"], IMAGE)
        row = Announcement.objects.get(pk=draft["id"])
        self.assertEqual(row.status, "submitted")
        self.assertEqual(
            serialize_announcement(row)["channel_deliveries"],
            {
                "email": {"state": "submitted", "external_id": ""},
                "slack": {"state": "submitted", "external_id": "123.456"},
                "telegram": {"state": "submitted", "external_id": "12"},
            },
        )

    def test_slack_required_and_telegram_optional(self):
        draft = self.draft(mapped=False)
        with self.assertRaisesMessage(LaunchError, "Configure the course's DTC Slack channel"):
            self.command("approve", id=draft["id"], expected_revision=draft["revision"])
        draft = self.draft(telegram="")
        self.assertIsNone(draft["destinations"]["telegram"])
        payload = self.arm(draft)
        with patch("requests.post", side_effect=requests.Timeout) as post:
            dispatch_announcement(None, payload)
            dispatch_announcement(None, payload)
        post.assert_called_once()
        row = Announcement.objects.get(pk=draft["id"])
        self.assertEqual(row.status, "ambiguous")
        self.assertEqual(set(serialize_announcement(row)["channel_deliveries"]), {"email", "slack"})

    def test_mapping_change_fences_queued_job(self):
        draft = self.draft()
        payload = self.arm(draft)
        self.command(
            "assignment_save",
            course_id=str(self.course.pk),
            expected_revision=2,
            slack_channel_id="C987654321",
        )
        with patch("requests.post") as post:
            dispatch_announcement(None, payload)
        post.assert_not_called()
        row = Announcement.objects.get(pk=draft["id"])
        self.assertEqual(row.status, "draft")
        self.assertIsNone(row.approved_revision)

    def test_runtime_config_change_fences_queued_job(self):
        draft = self.draft()
        payload = self.arm(draft)
        with (
            override_settings(COURSE_TELEGRAM_DESTINATIONS={"test": "different-chat"}),
            patch("requests.post") as post,
        ):
            dispatch_announcement(None, payload)
        post.assert_not_called()
        self.assertEqual(Announcement.objects.get(pk=draft["id"]).status, "draft")

    def test_duplicate_worker_during_post_preserves_first_worker_receipt(self):
        payload = self.arm(self.draft(telegram=""))
        slack = Mock(status_code=200)
        slack.json.return_value = {"ok": True, "channel": SLACK, "ts": "123.456"}

        def post_with_retry(*args, **kwargs):
            dispatch_announcement(None, payload)
            return slack

        with patch("requests.post", side_effect=post_with_retry) as post:
            dispatch_announcement(None, payload)
        post.assert_called_once()
        row = Announcement.objects.get(pk=payload["announcement_id"])
        self.assertEqual(row.status, "submitted")
        self.assertEqual(row.reason_code, "")
        self.assertEqual(row.deliveries.get(recipient_key="email").state, "no_audience")

    def test_simulation_approval_cannot_turn_into_a_live_send(self):
        with override_settings(COURSE_ANNOUNCEMENTS_ENABLED=False):
            payload = self.arm(self.draft())
        with patch("requests.post") as post:
            dispatch_announcement(None, payload)
        post.assert_not_called()
        self.assertEqual(Announcement.objects.get(pk=payload["announcement_id"]).status, "draft")
