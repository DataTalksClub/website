"""Query budgets for the Slack vouch, redeem and request routes.

Prod evidence (live ``28170dd``): ``POST /community/slack/vouch/<uuid>/`` did
26 primary statements, ``GET`` rendered in ~1.2 s, ``POST redeem`` did 8-10
primary statements even on 403 paths, and ``GET/POST /community/slack/``
took ~1 s. Each request pays a WireGuard round trip per primary statement,
so the budgets below pin the statement counts that caused it:

* the vouch POST no longer reads the request before its service call (the
  service re-reads it under the graph lock anyway), and anonymous POSTs are
  refused before any database read;
* ``active_member`` folds the verified/banned tail into the membership
  lookup (two statements become one on the success path);
* the vouch join check reuses the applicant standing aggregate instead of a
  second ``require_not_joined`` read, and the standing aggregate folds the
  identity-eligibility read in (no ``identity_state`` row query for freshly
  joined user objects);
* post-write renders ride the standby through ``caught_up_replica_reads``.

The local test database has no replica, so every statement lands on
``default``; the budgets pin totals, and ``test_standby_handoff_names``
pins the route names the integration coordinator adds to
``DB_REPLICA_UNTIL_WRITE_URL_NAMES`` (``website/settings/base.py`` is owned
by another worker).
"""

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from slack_access import services
from slack_access.models import Application, Membership, MonitorState, RosterMember
from slack_access.views import STANDBY_SAFE_UNTIL_WRITE_ROUTE_NAMES

ENV_URL = "https://join.slack.com/t/synthetic-env/shared_invite/staff-canary"


def _person(name, *, verified=True):
    user = get_user_model().objects.create_user(username=name, email=f"dev+{name}@dtcdev.click")
    EmailAddress.objects.create(user=user, email=user.email, verified=verified, primary=True)
    return user


@override_settings(SLACK_INVITE_URL=ENV_URL, SLACK_WORKSPACE_ID="TSPEEDWS1")
class VouchRedeemSpeedTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        MonitorState.objects.get_or_create(key="graph")

    def setUp(self):
        self.applicant = _person("vr-applicant")
        self.sponsor_user = _person("vr-sponsor")
        self.sponsor = Membership.objects.create(user=self.sponsor_user, slack_user_id="UVR0001")
        RosterMember.objects.create(
            workspace_id="TSPEEDWS1",
            slack_user_id="UVR0001",
            membership=self.sponsor,
            slack_state=RosterMember.SlackState.ACTIVE,
            baseline_validated=True,
            state_source="roster",
            state_recorded_at=timezone.now(),
        )

    def _apply(self, sponsor=True):
        return services.apply(self.applicant, sponsor=self.sponsor if sponsor else None)

    def test_active_member_costs_one_statement(self):
        with self.assertNumQueries(1):
            self.assertEqual(services.active_member(self.sponsor_user), self.sponsor)

    def test_active_member_failure_costs_two_statements(self):
        outsider = _person("vr-outsider")
        with self.assertNumQueries(2):
            with self.assertRaises(services.ActiveSlackMembershipRequired):
                services.active_member(outsider)

    def test_standing_check_costs_one_statement_for_a_fresh_user_object(self):
        # A user joined by the service (no cached identity row) previously
        # paid an extra ``accounts_ext_identitystate`` read on top of the
        # verified/banned aggregate.
        fresh = get_user_model().objects.get(pk=self.applicant.pk)
        with self.assertNumQueries(1):
            services._verified_unbanned(fresh)

    def test_appealing_costs_no_statement_for_a_pending_request(self):
        application = self._apply(sponsor=False)
        with self.assertNumQueries(0):
            self.assertFalse(services.appealing(application))

    def test_vouch_get_costs_four_statements_for_a_member(self):
        application = self._apply(sponsor=False)
        url = reverse("slack-access:vouch", args=[application.vouch_key])
        self.client.force_login(self.sponsor_user)
        self.client.get(url)  # Warms per-process caches, like production workers.
        with self.assertNumQueries(4):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Confirm my vouch")

    def test_vouch_get_costs_one_statement_anonymous(self):
        application = self._apply(sponsor=False)
        url = reverse("slack-access:vouch", args=[application.vouch_key])
        self.client.get(url)  # Warms per-process caches, like production workers.
        with self.assertNumQueries(1):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_vouch_post_success_within_budget(self):
        application = self._apply(sponsor=False)
        url = reverse("slack-access:vouch", args=[application.vouch_key])
        self.client.force_login(self.sponsor_user)
        self.client.get(url)  # Warms the page chrome, like production workers.
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.post(url, {"acknowledge": "on"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Your vouch is recorded.")
        # session, user, rate counter, graph lock, member, locked request,
        # vouch decision, applicant standing, approval, approval decision,
        # invite, the durable delivery (5) and the transaction savepoints.
        self.assertLessEqual(len(ctx), 22, self._describe(ctx))
        application.refresh_from_db()
        self.assertEqual(application.sponsor_id, self.sponsor.pk)
        self.assertEqual(application.state, Application.State.APPROVED)

    def test_vouch_post_replay_within_budget(self):
        application = self._apply(sponsor=False)
        url = reverse("slack-access:vouch", args=[application.vouch_key])
        self.client.force_login(self.sponsor_user)
        self.client.get(url)  # Warms the page chrome, like production workers.
        self.client.post(url, {"acknowledge": "on"})
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.post(url, {"acknowledge": "on"})
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(ctx), 8, self._describe(ctx))

    def test_vouch_post_refuses_a_non_member_cheaply(self):
        application = self._apply(sponsor=False)
        outsider = _person("vr-stranger")
        self.client.force_login(outsider)
        url = reverse("slack-access:vouch", args=[application.vouch_key])
        self.client.get(url)  # Warms the page chrome, like production workers.
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.post(url, {"acknowledge": "on"})
        self.assertEqual(response.status_code, 403)
        self.assertLessEqual(len(ctx), 9, self._describe(ctx))
        application.refresh_from_db()
        self.assertIsNone(application.sponsor_id)

    def test_vouch_post_refuses_anonymous_without_a_database_read(self):
        application = self._apply(sponsor=False)
        url = reverse("slack-access:vouch", args=[application.vouch_key])
        with self.assertNumQueries(0):
            response = self.client.post(url, {"acknowledge": "on"})
        self.assertEqual(response.status_code, 403)

    def test_redeem_get_costs_two_statements(self):
        token = self._approved_token()
        url = reverse("slack-access:redeem", args=[token])
        self.client.force_login(self.applicant)
        self.client.get(url)  # Warms the page chrome, like production workers.
        with self.assertNumQueries(2):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_redeem_post_success_within_budget(self):
        token = self._approved_token()
        url = reverse("slack-access:redeem", args=[token])
        self.client.force_login(self.applicant)
        self.client.get(url)  # Warms the page chrome, like production workers.
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.post(url)
        self.assertRedirects(response, ENV_URL, fetch_redirect_response=False)
        # session, user, rate counter, graph lock, applicant standing, locked
        # request, upstream destination, consume and decision, savepoints.
        self.assertLessEqual(len(ctx), 11, self._describe(ctx))

    def test_redeem_post_bad_token_403_within_budget(self):
        self._apply(sponsor=False)
        url = reverse("slack-access:redeem", args=["bad-token"])
        self.client.force_login(self.applicant)
        self.client.get(url)  # Warms the page chrome, like production workers.
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.post(url)
        self.assertEqual(response.status_code, 403)
        # No destination read, no consume, no decision: counter, lock,
        # standing and the locked request read only.
        self.assertLessEqual(len(ctx), 9, self._describe(ctx))

    def test_application_get_within_budget(self):
        application = self._apply(sponsor=False)
        services.vouch(self.sponsor_user, application.vouch_key)
        url = reverse("slack-access:application")
        self.client.force_login(self.applicant)
        self.client.get(url)  # Warms per-process caches, like production workers.
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(ctx), 7, self._describe(ctx))

    def test_standby_handoff_names(self):
        self.assertEqual(
            STANDBY_SAFE_UNTIL_WRITE_ROUTE_NAMES,
            frozenset(
                {
                    "slack-access:vouch",
                    "slack-access:redeem",
                    "slack-access:application",
                    "slack-access:invite",
                }
            ),
        )
        application = self._apply(sponsor=False)
        for name in STANDBY_SAFE_UNTIL_WRITE_ROUTE_NAMES:
            if name == "slack-access:vouch":
                reverse(name, args=[application.vouch_key])
            elif name == "slack-access:redeem":
                reverse(name, args=["token"])
            else:
                reverse(name)

    def _approved_token(self):
        from community_base.mail.models import EmailDelivery

        application = self._apply(sponsor=False)
        services.vouch(self.sponsor_user, application.vouch_key)
        url = (
            EmailDelivery.objects.filter(template_key="slack-access")
            .get()
            .context_data["invite_url"]
        )
        return url.rstrip("/").rsplit("/", 1)[1]

    def _describe(self, ctx):
        return f"{len(ctx)} queries:\n" + "\n".join(q["sql"][:160] for q in ctx.captured_queries)
