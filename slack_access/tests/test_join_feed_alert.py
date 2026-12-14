from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from community_base.mail.models import EmailDelivery
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from slack_access.joins import JoinReport, ingest
from slack_access.models import JoinObservation, MemberJoinEvent, MonitorState
from slack_access.slack_api import SlackMember


@override_settings(
    SLACK_WORKSPACE_ID="TTEST01",
    SLACK_JOIN_FEED_SILENCE_MINUTES=30,
    COMMUNITY_BASE={
        "JOBS_BACKEND": "sync",
        "MAIL_BACKEND": "memory",
        "SITE_KEY": "dtc",
        "SITE_URL": "https://datatalks.club",
        "MAIL_PREFERENCE_RESOLVER": "course_management.mail_preferences.resolve_mail_preference",
    },
)
class JoinFeedAlertTests(TestCase):
    def test_silent_callback_with_new_roster_members_alerts_each_recipient_once_per_gap(self):
        start = timezone.now()
        MonitorState.objects.create(key="slack-joins", baseline_at=start - timedelta(days=1))
        members: list[SlackMember] = []
        client = SimpleNamespace(members=lambda: members)
        deliveries = EmailDelivery.objects.filter(purpose="ops-alert")

        def poll(at):
            with (
                patch("slack_access.monitoring.client_from_settings", return_value=client),
                patch("slack_access.join_feed_alert.timezone.now", return_value=at),
            ):
                call_command("monitor_slack_joins", stdout=StringIO())

        poll(start)
        self.assertFalse(deliveries.exists())
        members.append(SlackMember("UNEW001"))
        poll(start)
        self.assertTrue(JoinObservation.objects.filter(slack_user_id="UNEW001").exists())
        poll(start + timedelta(minutes=29))
        self.assertFalse(deliveries.exists())
        poll(start + timedelta(minutes=30))
        poll(start + timedelta(hours=2))
        self.assertCountEqual(
            deliveries.values_list("recipient_email", flat=True),
            ["dev@dtcdev.click", "alexey@datatalks.club"],
        )

        with patch("slack_access.joins.timezone.now", return_value=start + timedelta(hours=3)):
            ingest(JoinReport("TTEST01", "UNEW001", "EvFixture1", start, None))
        self.assertTrue(MemberJoinEvent.objects.filter(event_id="EvFixture1").exists())
        poll(start + timedelta(hours=4))
        self.assertEqual(deliveries.count(), 2)
        members.append(SlackMember("UNEW002"))
        poll(start + timedelta(hours=4))
        poll(start + timedelta(hours=5))
        self.assertEqual(deliveries.count(), 4)
