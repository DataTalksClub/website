"""Requested Slack invitations are sent by hand: a request waiting over a day alerts.

Replaces the dead-destination streak signal (intake 62522b65): the invite no
longer leads to a shared Slack link, so there is no destination to go dead.
What can go wrong now is an approved applicant whose request nobody works.
"""

from datetime import UTC, datetime, timedelta

from community_base.mail.models import EmailDelivery
from django.test import override_settings

from slack_access import services
from slack_access.invite_join_alert import (
    LOOKBACK,
    WAIT,
    alert_if_invites_not_joining,
    waiting_requests,
)
from slack_access.models import Application, Decision, InviteDestination, Membership

from .test_invite import ENV_URL, Base

ALERT_SETTINGS = {
    "JOBS_BACKEND": "sync",
    "MAIL_BACKEND": "memory",
    "SITE_KEY": "dtc",
    "SITE_URL": "https://datatalks.club",
    "MAIL_PREFERENCE_RESOLVER": "course_management.mail_preferences.resolve_mail_preference",
}


class WaitingRequestsMixin(Base):
    """Applications as ``services._consume`` leaves them, at a chosen time."""

    #: Noon, so "the same UTC day" and "the next one" are a fixed distance away.
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)

    def ask(self, application, *, ago):
        """One ``request_invite_review`` Decision, ``ago`` before ``now``."""

        decision = Decision.objects.create(
            application=application, actor=application.user, action="request_invite_review"
        )
        Decision.objects.filter(pk=decision.pk).update(created_at=self.now - ago)
        return decision

    def asked(self, name, *, ago):
        """Approved, confirmed and asked ``ago`` before ``now``; not joined."""

        application = services.apply(self.person(name), sponsor=self.sponsor)
        application = services.review(self.staff, application.pk, approve=True)
        Application.objects.filter(pk=application.pk).update(
            approved_at=self.now - ago - timedelta(minutes=5),
            redirect_issued_at=self.now - ago - timedelta(minutes=5),
            redirect_consumed_at=self.now - ago,
        )
        self.ask(application, ago=ago)
        return application


@override_settings(SLACK_INVITE_URL=ENV_URL, COMMUNITY_BASE=ALERT_SETTINGS)
class InvitationWaitingAlertTests(WaitingRequestsMixin):
    def setUp(self):
        super().setUp()
        self.alerts = EmailDelivery.objects.filter(purpose="ops-alert")

    def check(self, now=None):
        return alert_if_invites_not_joining(now=now or self.now)

    def test_the_wait_is_one_day(self):
        self.assertEqual(WAIT, timedelta(hours=24))
        self.assertEqual(LOOKBACK, timedelta(days=14))

    def test_nothing_alerts_below_24_hours(self):
        self.asked("fresh-a", ago=timedelta(minutes=5))
        self.asked("fresh-b", ago=timedelta(hours=12))
        self.asked("fresh-c", ago=timedelta(hours=23, minutes=59))
        self.assertEqual(waiting_requests(now=self.now), 0)
        self.assertFalse(self.check())
        self.assertFalse(self.alerts.exists())
        # Two minutes later the oldest has waited a day.
        self.assertEqual(waiting_requests(now=self.now + timedelta(minutes=2)), 1)

    def test_a_request_older_than_24_hours_alerts_once_a_utc_day_with_the_count(self):
        self.asked("wait-a", ago=timedelta(hours=30))
        self.asked("wait-b", ago=timedelta(hours=25))
        self.asked("wait-c", ago=timedelta(hours=20))
        self.assertEqual(waiting_requests(now=self.now), 2)
        self.assertTrue(self.check())
        self.assertCountEqual(
            self.alerts.values_list("recipient_email", "idempotency_key"),
            [
                ("dev@dtcdev.click", "slack-invite-waiting:20261225:ops"),
                ("alexey@datatalks.club", "slack-invite-waiting:20261225:owner"),
            ],
        )
        for context in self.alerts.values_list("context_data", flat=True):
            self.assertEqual(context["alert_kind"], "Slack invitations are waiting to be sent")
            summary = context["alert_summary"]
            self.assertTrue(summary.startswith("2 approved applicants asked"), summary)
            self.assertIn("24 hours", summary)
            # Who to invite is in the operator tool, never in the notice; and the
            # notice points at invitations by email, never at a shared link's value.
            self.assertNotIn("@", summary)
            self.assertNotIn("slack.com", summary)
            self.assertNotIn("/studio/slack/destination/", summary)
        # Every later run of the same UTC day is the same notice.
        self.assertTrue(self.check(self.now + timedelta(hours=5)))
        self.assertTrue(self.check(self.now + timedelta(hours=11, minutes=59)))
        self.assertEqual(self.alerts.count(), 2)
        # The next UTC day says so again, with that day's count.
        self.assertTrue(self.check(self.now + timedelta(hours=12)))
        self.assertEqual(self.alerts.count(), 4)
        tomorrow = self.alerts.get(idempotency_key="slack-invite-waiting:20261226:ops")
        self.assertTrue(tomorrow.context_data["alert_summary"].startswith("3 approved applicants"))

    def test_a_join_removes_the_request_from_the_count(self):
        waiting = self.asked("join-a", ago=timedelta(hours=30))
        joined = self.asked("join-b", ago=timedelta(hours=30))
        self.assertEqual(waiting_requests(now=self.now), 2)
        services.observe_join("UWAITJOIN1", email=joined.user.email, joined_at=self.now)
        self.assertEqual(Application.objects.get(pk=joined.pk).state, Application.State.JOINED)
        self.assertEqual(waiting_requests(now=self.now), 1)
        services.observe_join("UWAITJOIN2", email=waiting.user.email, joined_at=self.now)
        self.assertEqual(waiting_requests(now=self.now), 0)
        self.assertFalse(self.check())
        self.assertFalse(self.alerts.exists())

    def test_a_present_membership_removes_the_request_from_the_count(self):
        """Already in the workspace roster, whatever the application still says."""

        application = self.asked("present-a", ago=timedelta(hours=30))
        member = Membership.objects.create(
            user=application.user, slack_user_id="UWAITPRES1", present=False
        )
        self.assertEqual(waiting_requests(now=self.now), 1)
        Membership.objects.filter(pk=member.pk).update(present=True)
        self.assertEqual(Application.objects.get(pk=application.pk).joined_at, None)
        self.assertEqual(waiting_requests(now=self.now), 0)
        self.assertFalse(self.check())

    def test_only_an_approved_application_waits(self):
        for state in Application.State:
            with self.subTest(state=state):
                application = self.asked(f"state-{state.value}", ago=timedelta(hours=30))
                Application.objects.filter(pk=application.pk).update(state=state)
                expected = 1 if state == Application.State.APPROVED else 0
                self.assertEqual(waiting_requests(now=self.now), expected)
                Application.objects.filter(pk=application.pk).update(
                    state=Application.State.REJECTED
                )
        self.assertFalse(self.check())
        self.assertFalse(self.alerts.exists())

    def test_a_declined_or_revoked_request_stops_waiting(self):
        """Through the real paths: a reviewer's decline and a sponsor's ban."""

        declined = self.asked("gone-a", ago=timedelta(hours=30))
        self.asked("gone-b", ago=timedelta(hours=30))
        self.assertEqual(waiting_requests(now=self.now), 2)
        Application.objects.filter(pk=declined.pk).update(state=Application.State.PENDING)
        services.review(self.staff, declined.pk, approve=False)
        self.assertEqual(waiting_requests(now=self.now), 1)
        services.ban(self.staff, self.sponsor.pk)
        self.assertEqual(waiting_requests(now=self.now), 0)

    def test_an_approval_that_never_confirmed_is_not_a_request(self):
        """No click, no queue: an unconfirmed or re-issued invite owes nothing yet."""

        application = services.apply(self.person("silent-a"), sponsor=self.sponsor)
        services.review(self.staff, application.pk, approve=True)
        Application.objects.filter(pk=application.pk).update(
            redirect_issued_at=self.now - timedelta(hours=30)
        )
        self.assertEqual(waiting_requests(now=self.now), 0)
        # A request that belongs to an earlier confirmation no longer counts
        # once the invite was replaced (``redirect_consumed_at`` cleared) ...
        self.ask(application, ago=timedelta(hours=30))
        self.assertEqual(waiting_requests(now=self.now), 0)
        # ... nor after a new confirmation that is younger than a day.
        Application.objects.filter(pk=application.pk).update(
            redirect_consumed_at=self.now - timedelta(hours=2)
        )
        self.ask(application, ago=timedelta(hours=2))
        self.assertEqual(waiting_requests(now=self.now), 0)
        self.assertEqual(waiting_requests(now=self.now + timedelta(hours=23)), 1)

    def test_the_newest_request_restarts_the_day(self):
        application = self.asked("again-a", ago=timedelta(hours=40))
        self.assertEqual(waiting_requests(now=self.now), 1)
        self.ask(application, ago=timedelta(hours=1))
        self.assertEqual(waiting_requests(now=self.now), 0)
        self.assertFalse(self.check())

    def test_requests_older_than_the_lookback_are_not_todays_queue(self):
        self.asked("old-a", ago=LOOKBACK + timedelta(hours=1))
        self.assertEqual(waiting_requests(now=self.now), 0)
        self.assertFalse(self.check())
        self.asked("old-b", ago=LOOKBACK - timedelta(hours=1))
        self.assertEqual(waiting_requests(now=self.now), 1)

    def test_the_alert_does_not_depend_on_the_upstream_destination(self):
        """Replaces the rotation test: a stored, rotated or unreadable link is irrelevant."""

        self.asked("dest-a", ago=timedelta(hours=30))
        InviteDestination.objects.create(
            key="slack-invite", ciphertext="unreadable", rotated_at=self.now - timedelta(hours=1)
        )
        with override_settings(SLACK_INVITE_URL=""):
            self.assertTrue(self.check())
        self.assertEqual(
            sorted(self.alerts.values_list("idempotency_key", flat=True)),
            ["slack-invite-waiting:20261225:ops", "slack-invite-waiting:20261225:owner"],
        )

    def test_a_confirmed_click_is_what_the_alert_counts(self):
        """End to end: the real confirmation, then a day with no invitation sent."""

        application = services.review(self.staff, self.apply().pk, approve=True)
        self.client.force_login(self.applicant)
        self.assertEqual(
            self.client.post("/community/slack", {"action": "redeem"}).status_code, 302
        )
        confirmed_at = Application.objects.get(pk=application.pk).redirect_consumed_at
        assert confirmed_at is not None
        self.assertEqual(waiting_requests(now=confirmed_at + timedelta(hours=23)), 0)
        self.assertEqual(waiting_requests(now=confirmed_at + timedelta(hours=24, minutes=1)), 1)
        # Pressing again writes nothing, so it cannot push the alert back.
        self.client.post("/community/slack", {"action": "redeem"})
        self.assertEqual(waiting_requests(now=confirmed_at + timedelta(hours=24, minutes=1)), 1)
        services.observe_join("UWAITREAL1", email=self.applicant.email, joined_at=confirmed_at)
        self.assertEqual(waiting_requests(now=confirmed_at + timedelta(hours=24, minutes=1)), 0)
