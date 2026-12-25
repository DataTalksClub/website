"""Intake 62522b65: a dead upstream Slack link shows as opened invites that never join."""

from datetime import timedelta

from community_base.mail.models import EmailDelivery
from django.test import override_settings
from django.utils import timezone

from slack_access import services
from slack_access.invite_join_alert import alert_if_invites_not_joining
from slack_access.models import Application, InviteDestination

from .test_invite import ENV_URL, Base


@override_settings(
    SLACK_INVITE_URL=ENV_URL,
    COMMUNITY_BASE={
        "JOBS_BACKEND": "sync",
        "MAIL_BACKEND": "memory",
        "SITE_KEY": "dtc",
        "SITE_URL": "https://datatalks.club",
        "MAIL_PREFERENCE_RESOLVER": "course_management.mail_preferences.resolve_mail_preference",
    },
)
class InviteJoinGapAlertTests(Base):
    def setUp(self):
        super().setUp()
        self.now = timezone.now()
        self.alerts = EmailDelivery.objects.filter(purpose="ops-alert")

    def opened(self, name, *, ago, joined_after=None):
        application = services.apply(self.person(name), sponsor=self.sponsor)
        opened_at = self.now - ago
        Application.objects.filter(pk=application.pk).update(
            state=Application.State.JOINED if joined_after else Application.State.APPROVED,
            redirect_consumed_at=opened_at,
            joined_at=opened_at + joined_after if joined_after else None,
        )
        return application

    def check(self, now=None):
        return alert_if_invites_not_joining(now=now or self.now)

    def test_three_opened_invites_in_a_row_without_a_join_alert_once_a_day(self):
        self.opened("gap-a", ago=timedelta(hours=5))
        self.opened("gap-b", ago=timedelta(hours=3))
        self.assertFalse(self.check())
        self.opened("gap-c", ago=timedelta(minutes=20))
        # The newest opening has not had its half hour yet.
        self.assertFalse(self.check())
        self.assertFalse(self.alerts.exists())
        self.assertTrue(self.check(self.now + timedelta(minutes=15)))
        self.assertTrue(self.check(self.now + timedelta(minutes=25)))
        self.assertCountEqual(
            self.alerts.values_list("recipient_email", flat=True),
            ["dev@dtcdev.click", "alexey@datatalks.club"],
        )
        summary = self.alerts.first().context_data["alert_summary"]
        self.assertIn("/studio/slack/destination/", summary)
        self.assertNotIn("join.slack.com", summary)
        self.assertNotIn("@", summary)

    def test_a_join_through_the_invite_clears_the_signal(self):
        self.opened("ok-a", ago=timedelta(hours=5))
        self.opened("ok-b", ago=timedelta(hours=4), joined_after=timedelta(minutes=3))
        self.opened("ok-c", ago=timedelta(hours=3))
        self.assertFalse(self.check())
        self.assertFalse(self.alerts.exists())

    def test_a_late_manual_addition_does_not_hide_a_dead_destination(self):
        self.opened("late-a", ago=timedelta(hours=9), joined_after=timedelta(hours=6))
        self.opened("late-b", ago=timedelta(hours=4))
        self.opened("late-c", ago=timedelta(hours=3))
        self.assertTrue(self.check())
        self.assertEqual(self.alerts.count(), 2)

    def test_openings_before_a_rotation_do_not_count_against_the_new_destination(self):
        for name, hours in (("old-a", 5), ("old-b", 4), ("old-c", 3)):
            self.opened(name, ago=timedelta(hours=hours))
        InviteDestination.objects.create(
            key="slack-invite", ciphertext="x", rotated_at=self.now - timedelta(hours=1)
        )
        self.assertFalse(self.check())
        self.assertFalse(self.alerts.exists())
