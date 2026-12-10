"""Pin the Slack form POST round-trip budget (intake 1c6399a0).

Prod access-log phases showed ``POST /community/slack/`` and
``POST /community/slack/vouch/<key>/`` spending nearly all their time in
14-23 sequential primary-database round trips (no Slack API or mail call
runs in either request).  The per-user rate counter is one autocommit statement, the
graph lock one read, and the verified/unbanned checks one read; the
decisions themselves are unchanged.

Intake 7e1c92f6: the counter's retention delete moved to the worker's hourly
``slack_access.rate-limit-purge`` schedule, and the application page's two
button posts (``redeem``, ``reissue``) branch before the page reads the
Application or builds the questionnaire form.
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
from slack_access.invitation_delivery import mint_invite
from slack_access.models import ActionBucket, Application, Decision, Membership, MonitorState
from slack_access.rate_limits import (
    LIMIT,
    PURGE_HANDLER,
    PURGE_SCHEDULE,
    AdmissionDenied,
    admit,
    purge_expired,
)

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


JOIN = "/slack?join=1"
#: Measured when the request moved to the Join Slack form (AC revisions 4-5;
#: the old request-page POST was 12): session, user, rate counter, the
#: existing-request check, saved answers, the newsletter question's course and
#: event registration reads, the intent insert, the graph lock, standing,
#: application, decision, LinkedIn evidence (lookup + insert), the profile
#: (read, get_or_create, update), the intent's completion, the follow-up job,
#: the session save, and their savepoints.
JOIN_POST_BUDGET = 31


def _describe(ctx):
    return f"{len(ctx)} queries:\n" + "\n".join(q["sql"][:140] for q in ctx.captured_queries)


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

    def test_join_post_creates_the_request_within_budget(self):
        # The request is made on the Join Slack form of /slack (AC revisions
        # 4-5), through the onboarding engine; the request page no longer
        # takes a questionnaire.
        self.client.force_login(self.applicant)
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.post(JOIN, {"about_me": "c"})
        self.assertRedirects(
            response, reverse("slack-access:application"), fetch_redirect_response=False
        )
        self.assertLessEqual(len(ctx), JOIN_POST_BUDGET, msg=_describe(ctx))
        self.assertFalse(any(q["sql"].startswith("DELETE") for q in ctx.captured_queries))
        application = Application.objects.get(user=self.applicant)
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertEqual(application.what, "c")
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
        # A first vouch now records an approval and durable invite delivery.
        flow = _flow(ctx)
        self.assertLessEqual(len(flow), 24, msg=f"Expected <= 24 queries, got {len(flow)}")
        application.refresh_from_db()
        self.assertEqual(application.sponsor_id, self.member.pk)
        self.assertEqual(application.state, Application.State.APPROVED)
        with CaptureQueriesContext(connection) as replay:
            response = self.client.post(url, {"acknowledge": "on"})
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(_flow(replay)), 13)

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
            services.reissue(banned)
        # Email matching stays case-insensitive.
        get_user_model().objects.filter(pk=self.applicant.pk).update(
            email=self.applicant.email.upper()
        )
        self.applicant.refresh_from_db()
        services.apply(self.applicant, who="a", work="b", what="c")

    def test_rate_counter_is_one_statement_and_keeps_window_semantics(self):
        now = timezone.now()
        admit(self.sponsor.pk, now=now - timedelta(days=2))
        with CaptureQueriesContext(connection) as ctx:
            admit(self.applicant.pk, now=now)
        # Only the upsert: no retention delete, no transaction around it.
        self.assertEqual(len(_writes(ctx)), 1)
        self.assertEqual(len(ctx), 1)
        self.assertTrue(ctx.captured_queries[0]["sql"].startswith("INSERT"))
        # The other subject's stale row waits for the worker's purge.
        self.assertEqual(ActionBucket.objects.count(), 2)
        with patch("slack_access.rate_limits.LIMIT", 2):
            admit(self.applicant.pk, now=now + timedelta(seconds=1))
            with self.assertRaises(AdmissionDenied) as denied:
                admit(self.applicant.pk, now=now + timedelta(seconds=10))
            self.assertEqual(denied.exception.retry_after, 50)
            # Denied hits do not extend the window or count further.
            with self.assertRaises(AdmissionDenied):
                admit(self.applicant.pk, now=now + timedelta(seconds=59))
            admit(self.applicant.pk, now=now + timedelta(seconds=60))
        bucket = ActionBucket.objects.get(window_started_at__gte=now)
        self.assertEqual(bucket.hits, 1)
        self.assertEqual(bucket.window_started_at, now + timedelta(seconds=60))

    def test_stale_own_window_restarts_without_the_purge(self):
        now = timezone.now()
        admit(self.applicant.pk, now=now - timedelta(days=2))
        admit(self.applicant.pk, now=now)
        bucket = ActionBucket.objects.get()
        self.assertEqual((bucket.hits, bucket.window_started_at), (1, now))

    def test_purge_deletes_only_counters_idle_for_a_day(self):
        now = timezone.now()
        admit(self.applicant.pk, now=now - timedelta(days=2))
        admit(self.sponsor.pk, now=now - timedelta(hours=23))
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(purge_expired(now=now), 1)
        self.assertEqual(len(ctx), 1)
        self.assertEqual(ActionBucket.objects.count(), 1)
        self.assertEqual(purge_expired(now=now), 0)

    def test_purge_runs_as_a_worker_schedule(self):
        from community_base.jobs.registry import registered_schedules

        from core.tests import test_bootstrap_context

        definition = next(d for d in registered_schedules() if d.name == PURGE_SCHEDULE)
        self.assertEqual(definition.handler, PURGE_HANDLER)
        # Production fires only the worker's allowlist (core.worker_schedules).
        result = test_bootstrap_context.BootstrapParserTests().import_deployed_settings(
            "production",
            command=(
                "from website.settings import worker; "
                f"assert {PURGE_SCHEDULE!r} in worker.WORKER_LOCAL_SCHEDULES"
            ),
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def _approved(self):
        application = services.apply(self.applicant, who="a", work="b", what="c")
        Application.objects.filter(pk=application.pk).update(state=Application.State.APPROVED)
        return application

    def _application_reads(self, ctx):
        table = f'"{Application._meta.db_table}"'
        return [
            q["sql"]
            for q in ctx.captured_queries
            # Rows of the Application itself (the standing check's EXISTS
            # subquery names the table too, but selects from accounts).
            if q["sql"].startswith(f"SELECT {table}.")
        ]

    def test_redeem_branch_reads_the_application_once_and_builds_no_form(self):
        application = self._approved()
        mint_invite(application)
        self.client.force_login(self.applicant)
        url = reverse("slack-access:application")
        with (
            patch("slack_access.views.ApplicationForm") as form,
            CaptureQueriesContext(connection) as ctx,
        ):
            response = self.client.post(url, {"action": "redeem"})
        self.assertEqual(response.status_code, 302)
        form.assert_not_called()
        # Only the locked read inside the service.
        reads = self._application_reads(ctx)
        self.assertEqual(len(reads), 1, reads)
        self.assertTrue(Application.objects.get(user=self.applicant).redirect_consumed_at)

    def test_redeem_branch_error_still_renders_the_application(self):
        self._approved()
        self.client.force_login(self.applicant)
        url = reverse("slack-access:application")
        with patch("slack_access.views.ApplicationForm") as form:
            response = self.client.post(url, {"action": "redeem"})
        self.assertEqual(response.status_code, 403)
        self.assertContains(response, "Your invitation could not be used", status_code=403)
        self.assertContains(response, "Status: Approved", status_code=403)
        form.assert_not_called()

    def test_reissue_branch_reads_the_application_once_and_builds_no_form(self):
        self._approved()
        self.client.force_login(self.applicant)
        url = reverse("slack-access:application")
        with (
            patch("slack_access.views.ApplicationForm") as form,
            CaptureQueriesContext(connection) as ctx,
        ):
            response = self.client.post(url, {"action": "reissue"})
        self.assertEqual(response.status_code, 302)
        form.assert_not_called()
        self.assertEqual(len(self._application_reads(ctx)), 1)
        self.assertTrue(Application.objects.get(user=self.applicant).redirect_digest)

    def test_without_a_request_the_page_and_its_post_lead_to_the_join_form(self):
        self.client.force_login(self.applicant)
        url = reverse("slack-access:application")
        # A member with no request starts on the Join Slack section of /slack.
        entry = self.client.get(url)
        self.assertEqual(entry["Location"], "/slack?join=1#join")
        stray = self.client.post(url, {"about_me": "c"})
        self.assertEqual(stray["Location"], "/slack?join=1#join")
        self.assertFalse(Application.objects.filter(user=self.applicant).exists())
        page = self.client.get(JOIN)
        if page.status_code == 404:
            # The landing's own record is seeded only in some test databases.
            self.skipTest("The Slack landing record is not seeded in this database.")
        self.assertContains(page, 'data-slack-join="form"')
        self.assertContains(page, "Request access")
        invalid = self.client.post(JOIN, {"about_me": ""})
        self.assertEqual(invalid.status_code, 200)
        self.assertContains(invalid, "Request access")
        self.assertContains(invalid, "a11y-error-summary")
        self.assertFalse(Application.objects.filter(user=self.applicant).exists())
        applied = self.client.post(JOIN, {"about_me": "c"})
        self.assertEqual(applied.status_code, 302)
        pending = self.client.get(url)
        self.assertContains(pending, "Option 1: ask a member to vouch for you")
        self.assertNotContains(pending, "Request access")

    def test_questionnaire_post_with_an_application_keeps_it(self):
        application = services.apply(self.applicant, who="a", work="b", what="c")
        self.client.force_login(self.applicant)
        url = reverse("slack-access:application")
        response = self.client.post(url, {"about_me": "z"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Option 1: ask a member to vouch for you")
        self.assertNotContains(response, "Request access")
        # The join form refuses too: it sends the person back to the panel.
        again = self.client.post(JOIN, {"about_me": "z"})
        self.assertEqual(again["Location"], "/slack?join=1#join")
        self.assertEqual(Application.objects.filter(user=self.applicant).count(), 1)
        application.refresh_from_db()
        self.assertEqual((application.who, application.work, application.what), ("a", "b", "c"))

    def test_refused_applicant_posting_the_questionnaire_sees_the_status_page(self):
        Application.objects.create(
            user=self.applicant, who="a", work="b", what="c", state=Application.State.BANNED
        )
        self.client.force_login(self.applicant)
        url = reverse("slack-access:application")
        response = self.client.post(url, {"about_me": "z"})
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Request access")
        self.assertEqual(Application.objects.filter(user=self.applicant).count(), 1)

    def test_unverified_account_gets_the_confirmation_link_not_a_request(self):
        unverified = self.person("unverified", verified=False)
        self.client.force_login(unverified)
        url = reverse("slack-access:application")
        self.assertEqual(self.client.post(url, {"about_me": "z"})["Location"], "/slack?join=1#join")
        response = self.client.post(JOIN, {"about_me": "z"})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/onboarding/sent/"))
        self.assertFalse(Application.objects.filter(user=unverified).exists())

    def test_limiter_still_guards_the_button_posts(self):
        self._approved()
        self.client.force_login(self.applicant)
        url = reverse("slack-access:application")
        with patch("slack_access.rate_limits.LIMIT", 1):
            self.client.post(url, {"action": "reissue"})
            denied = self.client.post(url, {"action": "redeem"})
        self.assertEqual(denied.status_code, 429)
        self.assertTrue(denied.has_header("Retry-After"))

    def test_limit_constant_unchanged(self):
        self.assertEqual(LIMIT, 30)
