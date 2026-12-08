"""Pin the Slack form POST round-trip budget (intake 1c6399a0).

Prod access-log phases showed ``POST /community/slack/`` and
``POST /community/slack/vouch/<key>/`` spending nearly all their time in
14-23 sequential primary-database round trips (no Slack API or mail call
runs in either request).  The per-user rate counter is two autocommit statements, the
graph lock one read, and the verified/unbanned checks one read; the
decisions themselves are unchanged.
"""

from datetime import timedelta
from unittest.mock import patch

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from slack_access import services
from slack_access.models import ActionBucket, Application, Decision, Membership, MonitorState
from slack_access.rate_limits import LIMIT, AdmissionDenied, admit

#: Page-chrome settings a warm worker serves from the shared cache tier.
_CHROME = ('"cb_config_setting"', '"core_operationalsetting"', '"core_sitenavigationmenu"')


def _flow(ctx):
    return [q["sql"] for q in ctx.captured_queries if not any(t in q["sql"] for t in _CHROME)]


def _writes(ctx):
    return [
        q["sql"]
        for q in ctx.captured_queries
        if not q["sql"].startswith(("SELECT", "SAVEPOINT", "RELEASE"))
    ]


@override_settings(SLACK_INVITE_URL="https://join.slack.com/t/synthetic/shared_invite/test")
class SlackPostRoundTripTests(TestCase):
    def person(self, name, *, verified=True):
        user = get_user_model().objects.create_user(username=name, email=f"dev+{name}@dtcdev.click")
        EmailAddress.objects.create(user=user, email=user.email, verified=verified, primary=True)
        return user

    def setUp(self):
        self.applicant = self.person("applicant")
        self.sponsor = self.person("sponsor")
        self.member = Membership.objects.create(user=self.sponsor, slack_user_id="U000001")
        MonitorState.objects.get_or_create(key="graph")

    def test_application_post_stays_within_budget(self):
        self.client.force_login(self.applicant)
        url = reverse("slack-access:application")
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.post(url, {"who": "a", "work": "b", "what": "c"})
        self.assertEqual(response.status_code, 302)
        # Session, user, rate counter (plus its retention DELETE outside
        # PostgreSQL), current application, the transaction, lock, standing,
        # application read + insert, decision, enrollment check.  Was 29.
        self.assertLessEqual(len(ctx), 13, msg=f"Expected <= 13 queries, got {len(ctx)}")
        application = Application.objects.get(user=self.applicant)
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertEqual(
            list(Decision.objects.filter(application=application).values_list("action", flat=True)),
            ["apply"],
        )
        self.assertEqual(ActionBucket.objects.get().hits, 1)

    def test_vouch_post_stays_within_budget(self):
        application = services.apply(self.applicant, who="a", work="b", what="c")
        self.client.force_login(self.sponsor)
        url = reverse("slack-access:vouch", args=[application.vouch_key])
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.post(url, {"acknowledge": "on"})
        self.assertEqual(response.status_code, 200)
        # Was 24 before the rendered page's own (cached) chrome reads.
        flow = _flow(ctx)
        self.assertLessEqual(len(flow), 13, msg=f"Expected <= 13 queries, got {len(flow)}")
        application.refresh_from_db()
        self.assertEqual(application.sponsor_id, self.member.pk)

    def test_non_member_vouch_is_refused_cheaply(self):
        application = services.apply(self.applicant, who="a", work="b", what="c")
        outsider = self.person("outsider")
        self.client.force_login(outsider)
        url = reverse("slack-access:vouch", args=[application.vouch_key])
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.post(url, {"acknowledge": "on"})
        self.assertEqual(response.status_code, 403)
        self.assertLessEqual(len(ctx), 11, msg=f"Expected <= 11 queries, got {len(ctx)}")
        application.refresh_from_db()
        self.assertIsNone(application.sponsor_id)

    def test_standing_check_keeps_its_errors_and_order(self):
        unverified = self.person("unverified", verified=False)
        with self.assertRaisesMessage(Exception, "A verified active account is required."):
            services.apply(unverified, who="a", work="b", what="c")
        Membership.objects.filter(pk=self.member.pk).update(banned_at=timezone.now())
        with self.assertRaisesMessage(Exception, "Slack access has been revoked."):
            services.active_member(self.sponsor)
        banned = self.person("banned")
        Application.objects.create(user=banned, who="a", work="b", what="c", state="banned")
        with self.assertRaisesMessage(Exception, "Slack access has been revoked."):
            services.issue_link(banned)
        # Email matching stays case-insensitive.
        get_user_model().objects.filter(pk=self.applicant.pk).update(
            email=self.applicant.email.upper()
        )
        self.applicant.refresh_from_db()
        services.apply(self.applicant, who="a", work="b", what="c")

    def test_rate_counter_is_one_statement_and_keeps_window_semantics(self):
        now = timezone.now()
        with CaptureQueriesContext(connection) as ctx:
            admit(self.applicant.pk, now=now)
        # The retention delete and the upsert; no transaction around them.
        self.assertEqual(len(_writes(ctx)), 2)
        self.assertEqual(len(ctx), 2)
        with patch("slack_access.rate_limits.LIMIT", 2):
            admit(self.applicant.pk, now=now + timedelta(seconds=1))
            with self.assertRaises(AdmissionDenied) as denied:
                admit(self.applicant.pk, now=now + timedelta(seconds=10))
            self.assertEqual(denied.exception.retry_after, 50)
            # Denied hits do not extend the window or count further.
            with self.assertRaises(AdmissionDenied):
                admit(self.applicant.pk, now=now + timedelta(seconds=59))
            admit(self.applicant.pk, now=now + timedelta(seconds=60))
        bucket = ActionBucket.objects.get()
        self.assertEqual(bucket.hits, 1)
        self.assertEqual(bucket.window_started_at, now + timedelta(seconds=60))

    def test_rate_counter_purges_other_stale_rows_and_restarts_its_own(self):
        now = timezone.now()
        admit(self.applicant.pk, now=now - timedelta(days=2))
        admit(self.sponsor.pk, now=now - timedelta(days=2))
        admit(self.applicant.pk, now=now)
        self.assertEqual(ActionBucket.objects.count(), 1)
        bucket = ActionBucket.objects.get()
        self.assertEqual((bucket.hits, bucket.window_started_at), (1, now))

    def test_limit_constant_unchanged(self):
        self.assertEqual(LIMIT, 30)
