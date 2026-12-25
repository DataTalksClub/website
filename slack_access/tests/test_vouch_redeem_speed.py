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

Prod evidence (``684f60b``): ``POST /slack`` held the global graph lock
across 9 primary statements (``500`` at ``dbp=5432 ms``) and
``POST /community/slack/`` did 10. The apply prechecks (standing, sponsor,
idempotency, membership) now run before ``_lock()``, so refusals and repeat
submits never touch the lock; the lock covers only the authoritative
request/sponsor recheck and the atomic writes. The standing aggregate
carries the idempotency flag (``has_application``) so the precheck adds no
statement. The request page reads its own row once with the LinkedIn
evidence joined in and the website-ban flag annotated, instead of two extra
round trips.

The local test database has no replica, so every statement lands on
``default``; the budgets pin totals, and ``test_standby_handoff_names``
pins the route names the integration coordinator adds to
``DB_REPLICA_UNTIL_WRITE_URL_NAMES`` (``website/settings/base.py`` is owned
by another worker).
"""

from contextlib import nullcontext
from unittest.mock import MagicMock, patch

from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.tests.test_signin_phases import routed_statements
from core.runtime_config import reset_runtime_settings_cache, runtime_setting_snapshot
from slack_access import rate_limits, services
from slack_access.models import ActionBucket, Application, Membership, MonitorState, RosterMember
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
        self.assertRedirects(
            response, reverse("slack-access:application"), fetch_redirect_response=False
        )
        # Measured 11, the budget this route already had: session, user, rate
        # counter, savepoint pair, graph lock, locked request with standing,
        # consume and its decision, then the invitation request the
        # confirmation opens (its EXISTS read and its Decision INSERT). The
        # upstream destination is no longer read at all.
        self.assertLessEqual(len(ctx), 11, self._describe(ctx))
        self.assertFalse(
            [q["sql"] for q in ctx.captured_queries if "invitedestination" in q["sql"]],
            self._describe(ctx),
        )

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
        # session, user, the onboarding entry's request check, the request
        # row (evidence joined, website ban annotated): no separate evidence
        # or ban round trips.
        self.assertLessEqual(len(ctx), 5, self._describe(ctx))

    def test_pending_application_get_within_budget(self):
        self._apply(sponsor=False)
        url = reverse("slack-access:application")
        self.client.force_login(self.applicant)
        self.client.get(url)  # Warms per-process caches, like production workers.
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ask a member to vouch")
        # Non-member pending GET skips current_member() and SharedLink reads via
        # _own_application() EXISTS annotations.
        self.assertFalse(
            any(
                q["sql"].startswith('SELECT "slack_access_membership".')
                for q in ctx.captured_queries
            ),
            self._describe(ctx),
        )
        self.assertFalse(
            any(
                q["sql"].startswith('SELECT "slack_access_sharedlink".')
                for q in ctx.captured_queries
            ),
            self._describe(ctx),
        )
        self.assertLessEqual(len(ctx), 5, self._describe(ctx))

    def test_consented_pending_application_without_links_skips_sharedlink_query(self):
        application = self._apply(sponsor=False)
        Application.objects.filter(pk=application.pk).update(
            vouch_profile_consented_at=timezone.now(),
            shared_links_saved_at=timezone.now(),
            vouch_display_name="Ada",
            vouch_bio="Data engineer",
        )
        url = reverse("slack-access:application")
        self.client.force_login(self.applicant)
        self.client.get(url)  # Warms per-process caches.
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            any(
                q["sql"].startswith('SELECT "slack_access_sharedlink".')
                for q in ctx.captured_queries
            ),
            self._describe(ctx),
        )
        self.assertLessEqual(len(ctx), 5, self._describe(ctx))

    def test_application_post_actions_within_primary_round_trip_budget(self):
        """With Redis rate limiting + standby pre-reads, each POST action keeps its primary budget.

        ``linkedin`` runs 4 primary statements; ``redeem`` runs 6, two of them
        the invitation request it opens.
        """
        url = reverse("slack-access:application")

        # 1. action=redeem (6 primary statements: lock, locked app+standing, update,
        # decision, and the invitation request the confirmation opens -- the
        # EXISTS read for an open request and its Decision INSERT; those two are
        # the whole increase over the former 4, and the destination is not read)
        application = self._apply(sponsor=False)
        services.vouch(self.sponsor_user, application.vouch_key)
        self.client.force_login(self.applicant)
        self.client.get(url)
        with (
            patch.object(rate_limits, "_admit_redis", return_value=True),
            CaptureQueriesContext(connection) as ctx,
        ):
            response = self.client.post(url, {"action": "redeem"})
        self.assertRedirects(response, url, fetch_redirect_response=False)
        non_auth_sql = [
            q["sql"]
            for q in ctx.captured_queries
            if not q["sql"].startswith(("SAVEPOINT", "RELEASE", "BEGIN", "COMMIT"))
            and '"django_session"' not in q["sql"]
            and not q["sql"].startswith('SELECT "accounts_user".')
        ]
        self.assertLessEqual(len(non_auth_sql), 6, self._describe(ctx))
        self.assertFalse([sql for sql in non_auth_sql if "invitedestination" in sql])

        # 2. action=linkedin (4 primary SQL: lock, locked app+standing+evidence, update, decision)
        li_user = _person("vr-li-budget")
        services.apply(li_user)
        self.client.force_login(li_user)
        self.client.get(url)
        with (
            patch.object(rate_limits, "_admit_redis", return_value=True),
            CaptureQueriesContext(connection) as ctx,
        ):
            response = self.client.post(
                url,
                {
                    "action": "linkedin",
                    "post_url": "https://www.linkedin.com/posts/ada_activity-1234567890",
                    "profile_url": "https://www.linkedin.com/in/ada-lovelace/",
                },
            )
        self.assertEqual(response.status_code, 302)
        non_auth_sql = [
            q["sql"]
            for q in ctx.captured_queries
            if not q["sql"].startswith(("SAVEPOINT", "RELEASE", "BEGIN", "COMMIT"))
            and '"django_session"' not in q["sql"]
            and not q["sql"].startswith('SELECT "accounts_user".')
        ]
        self.assertLessEqual(len(non_auth_sql), 4, self._describe(ctx))

    def test_rate_limit_redis_path_and_fail_closed_db_fallback(self):
        fake_client = MagicMock()
        # 1. Under limit -> admitted via Redis with 0 DB queries
        fake_client.eval.return_value = [1, int(timezone.now().timestamp() * 1000)]
        with (
            patch.object(rate_limits, "_raw_redis_client_and_key", return_value=(fake_client, "k")),
            self.assertNumQueries(0),
        ):
            rate_limits.admit(self.applicant.pk)
        fake_client.eval.assert_called_once()

        # 2. Over limit -> raises AdmissionDenied with Retry-After, 0 DB queries
        now_ms = int(timezone.now().timestamp() * 1000)
        fake_client.eval.return_value = [rate_limits.LIMIT + 1, now_ms - 10_000]
        with (
            patch.object(rate_limits, "_raw_redis_client_and_key", return_value=(fake_client, "k")),
            self.assertNumQueries(0),
            self.assertRaises(rate_limits.AdmissionDenied) as denied,
        ):
            rate_limits.admit(self.applicant.pk)
        self.assertGreaterEqual(denied.exception.retry_after, 49)
        self.assertLessEqual(denied.exception.retry_after, 51)

        # 3. Redis error -> falls back to PostgreSQL ActionBucket upsert (fail-closed)
        fake_client.eval.side_effect = RuntimeError("redis down")
        with (
            patch.object(rate_limits, "_raw_redis_client_and_key", return_value=(fake_client, "k")),
            self.assertNumQueries(1),
        ):
            rate_limits.admit(self.applicant.pk)
        self.assertEqual(ActionBucket.objects.count(), 1)

    def test_standby_handoff_names(self):
        self.assertEqual(
            STANDBY_SAFE_UNTIL_WRITE_ROUTE_NAMES,
            frozenset(
                {
                    "slack-access:vouch",
                    "slack-access:redeem",
                    "slack-access:application",
                    "slack-access:invite",
                    "slack-access:join-vouch",
                    "slack-access:join-linkedin",
                    "slack-access:join-code",
                }
            ),
        )
        self.assertTrue(
            STANDBY_SAFE_UNTIL_WRITE_ROUTE_NAMES <= settings.DB_REPLICA_UNTIL_WRITE_URL_NAMES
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


def _lock_index(ctx):
    """The first graph-lock statement, or ``None`` when the lock was skipped."""

    return next(
        (i for i, q in enumerate(ctx.captured_queries) if "slack_access_monitorstate" in q["sql"]),
        None,
    )


def _inside_lock(ctx):
    """Statements while the graph lock is held (savepoints excluded)."""

    idx = _lock_index(ctx)
    if idx is None:
        return []
    return [
        q["sql"]
        for q in ctx.captured_queries[idx:]
        if not q["sql"].startswith(("SAVEPOINT", "RELEASE"))
    ]


@override_settings(SLACK_INVITE_URL=ENV_URL, SLACK_WORKSPACE_ID="TSPEEDWS1")
class ApplyLockSplitTests(TestCase):
    """Pin the apply lock split (prod ``684f60b``: 9 statements under lock).

    The read-only prechecks (standing, sponsor, idempotency, membership)
    run before ``_lock()``; the lock covers only the authoritative
    request/sponsor recheck and the atomic writes. Refusals and repeat
    submits never acquire the lock at all.
    """

    @classmethod
    def setUpTestData(cls):
        MonitorState.objects.get_or_create(key="graph")

    def setUp(self):
        self.applicant = _person("al-applicant")
        self.sponsor_user = _person("al-sponsor")
        self.sponsor = Membership.objects.create(user=self.sponsor_user, slack_user_id="UAL0001")
        RosterMember.objects.create(
            workspace_id="TSPEEDWS1",
            slack_user_id="UAL0001",
            membership=self.sponsor,
            slack_state=RosterMember.SlackState.ACTIVE,
            baseline_validated=True,
            state_source="roster",
            state_recorded_at=timezone.now(),
        )

    def test_new_apply_holds_the_lock_for_six_statements(self):
        with CaptureQueriesContext(connection) as ctx:
            application = services.apply(self.applicant)
        self.assertEqual(application.state, Application.State.PENDING)
        # Lock, fresh standing and request check, request, decision, evidence upsert:
        # standing runs before the lock, skips current_member when
        # present_member is False, and evidence inserts via ON CONFLICT
        # without a pre-SELECT.
        self.assertEqual(len(_inside_lock(ctx)), 5, self._describe(ctx))
        self.assertLessEqual(len(ctx), 8, self._describe(ctx))

    def test_new_apply_with_sponsor_holds_the_lock_for_eight_statements(self):
        with CaptureQueriesContext(connection) as ctx:
            application = services.apply(self.applicant, sponsor=self.sponsor)
        self.assertEqual(application.sponsor_id, self.sponsor.pk)
        # As above, plus the locked sponsor recheck (with deactivated
        # roster status folded in via Exists).
        self.assertEqual(len(_inside_lock(ctx)), 6, self._describe(ctx))
        self.assertLessEqual(len(ctx), 10, self._describe(ctx))

    def test_repeat_apply_takes_no_lock(self):
        first = services.apply(self.applicant)
        with CaptureQueriesContext(connection) as ctx:
            application = services.apply(self.applicant)
        # The idempotent repeat answers from the lock-free precheck: the
        # standing aggregate (with the idempotency flag) and the request row.
        self.assertIsNone(_lock_index(ctx))
        self.assertLessEqual(len(ctx), 4, self._describe(ctx))
        self.assertEqual(application.pk, first.pk)

    def test_refused_applies_take_no_lock(self):
        unverified = _person("al-unverified", verified=False)
        with CaptureQueriesContext(connection) as ctx:
            with self.assertRaises(services.UnverifiedAccountEmail):
                services.apply(unverified)
        self.assertIsNone(_lock_index(ctx))
        banned = _person("al-banned")
        Application.objects.create(user=banned, state=Application.State.BANNED)
        with CaptureQueriesContext(connection) as ctx:
            with self.assertRaisesMessage(Exception, "Slack access has been revoked."):
                services.apply(banned)
        self.assertIsNone(_lock_index(ctx))
        outsider = _person("al-outsider")
        with CaptureQueriesContext(connection) as ctx:
            with self.assertRaises(services.ActiveSlackMembershipRequired):
                services.active_member(outsider)
        self.assertIsNone(_lock_index(ctx))

    def test_member_apply_is_refused_without_the_lock(self):
        with CaptureQueriesContext(connection) as ctx:
            with self.assertRaises(services.AlreadyInSlack):
                services.apply(self.sponsor_user)
        self.assertIsNone(_lock_index(ctx))

    def _describe(self, ctx):
        return f"{len(ctx)} queries:\n" + "\n".join(q["sql"][:160] for q in ctx.captured_queries)


def _after_auth(routed):
    """Statements after the session and user reads, without transaction control."""

    return [
        (alias, sql)
        for alias, sql in routed.statements
        if sql.strip().upper() not in {"BEGIN", "COMMIT"}
        and not sql.startswith(("SAVEPOINT", "RELEASE"))
        and '"django_session"' not in sql
        and not sql.startswith('SELECT "accounts_user"."id", "accounts_user"."password"')
        # Page chrome a warm worker serves from its process caches.
        and not any(table in sql for table in ('"cb_config_setting"', '"core_operationalsetting"'))
    ]


@override_settings(SLACK_INVITE_URL=ENV_URL, SLACK_WORKSPACE_ID="TSPEEDWS1")
class RequestPageStandbyTests(TransactionTestCase):
    """``GET /community/slack/`` reads the standby, in three statements at most.

    Prod (3 h): p95 571 ms, max 1001 ms with six statements, five of them on
    the primary: ``_own_application`` ran before the page's caught-up block,
    so a request that had written read its request row (and everything after
    it) from the remote primary, and a member without a request paid separate
    request, membership, completed-signup and ban reads. Outside a test
    transaction, like production, ``current_member`` is memoized per request.
    """

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        reset_runtime_settings_cache()
        runtime_setting_snapshot()
        MonitorState.objects.get_or_create(key="graph")
        self.applicant = _person("rp-applicant")
        self.member_user = _person("rp-member")
        self.member = Membership.objects.create(user=self.member_user, slack_user_id="URP0001")
        RosterMember.objects.create(
            workspace_id="TSPEEDWS1",
            slack_user_id="URP0001",
            membership=self.member,
            slack_state=RosterMember.SlackState.ACTIVE,
            baseline_validated=True,
            state_source="roster",
            state_recorded_at=timezone.now(),
        )

    def _get(self, user, *, lsn=None, around=nullcontext):
        url = reverse("slack-access:application")
        self.client.force_login(user)
        self.client.get(url)  # Warms per-process caches, like production workers.
        self.client.cookies.pop("_dtc_rw", None)
        with (
            patch("core.db_router.primary_wal_lsn", return_value=lsn),
            patch("core.db_router.replica_has_replayed", return_value=True),
            around(),
            routed_statements() as routed,
        ):
            response = self.client.get(url)
        return response, routed

    def test_pending_request_reads_two_standby_statements(self):
        services.apply(self.applicant)
        response, routed = self._get(self.applicant)
        self.assertContains(response, "Ask a member to vouch")
        statements = _after_auth(routed)
        # The entry's member state and the request row (evidence joined, ban,
        # membership and shared-link flags annotated).
        self.assertLessEqual(len(statements), 2, routed.describe())
        self.assertEqual([sql for alias, sql in routed.statements if alias == "primary"], [])

    def test_member_without_a_request_skips_the_request_row(self):
        response, routed = self._get(self.member_user)
        self.assertContains(response, "datatalks-club.slack.com")
        statements = _after_auth(routed)
        # The entry already found no request: its member state and the
        # (memoized) roster check answer the page; no request row read.
        self.assertLessEqual(len(statements), 2, routed.describe())
        self.assertFalse(
            [sql for _alias, sql in statements if '"slack_access_application"."id"' in sql],
            routed.describe(),
        )
        self.assertEqual([sql for alias, sql in statements if alias == "primary"], [])

    def test_completed_signup_without_a_request_stays_within_three_statements(self):
        from onboarding.models import PendingIntent

        PendingIntent.objects.create(
            user=self.applicant,
            action="slack",
            email=self.applicant.email,
            completed_at=timezone.now(),
            expires_at=timezone.now(),
        )
        response, routed = self._get(self.applicant)
        self.assertEqual(response.status_code, 200)
        statements = _after_auth(routed)
        # Member state (which carries the completed signup), the roster
        # check and the website-ban flag: no PendingIntent or request read.
        self.assertLessEqual(len(statements), 3, routed.describe())
        self.assertFalse(
            [sql for _alias, sql in statements if '"onboarding_pendingintent"."id"' in sql],
            routed.describe(),
        )
        self.assertEqual([sql for alias, sql in statements if alias == "primary"], [])

    def test_without_a_request_or_signup_the_page_still_leads_to_the_join_form(self):
        response, _routed = self._get(_person("rp-stranger"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/community/slack/join")

    def test_request_row_rides_the_caught_up_standby_after_a_write(self):
        """A GET that already wrote reads its request row from the caught-up standby."""

        from onboarding import services as onboarding_services

        services.apply(self.applicant)
        member_state = onboarding_services.member_state
        wrote: list[bool] = []

        def write_then_read(user, **kwargs):
            # Any write earlier in the request (here: before the entry's
            # member-state read) pins the reads after it to the primary.
            if not wrote:
                wrote.append(True)
                MonitorState.objects.filter(key="graph").update(baseline_at=None)
            return member_state(user, **kwargs)

        response, routed = self._get(
            self.applicant,
            lsn="0/16B3748",
            around=lambda: patch.object(onboarding_services, "member_state", write_then_read),
        )
        self.assertEqual(wrote, [True])
        self.assertContains(response, "Ask a member to vouch")
        primary = [sql for alias, sql in _after_auth(routed) if alias == "primary"]
        reads = [sql for alias, sql in _after_auth(routed) if alias == "standby"]
        self.assertTrue(
            any(sql.startswith('SELECT "slack_access_application"."id"') for sql in reads),
            routed.describe(),
        )
        # Only the injected write and the entry's own read that followed it
        # (``onboarding`` is outside the page's block) touch the primary.
        self.assertFalse(
            [sql for sql in primary if '"slack_access_application"."id"' in sql],
            routed.describe(),
        )
        self.assertLessEqual(len(primary), 2, routed.describe())

    def test_refused_redeem_rerenders_from_the_caught_up_standby(self):
        """The error page's request row is read inside the caught-up block too."""

        from slack_access import views

        services.apply(self.applicant)
        url = reverse("slack-access:application")
        self.client.force_login(self.applicant)
        self.client.get(url)
        self.client.cookies.pop("_dtc_rw", None)
        inside = []
        own_application = views._own_application
        block = views.caught_up_replica_reads

        def recording_block():
            from contextlib import contextmanager

            @contextmanager
            def wrapped():
                inside.append(True)
                try:
                    with block():
                        yield
                finally:
                    inside.pop()

            return wrapped()

        seen = []

        def recording_own_application(user):
            seen.append(bool(inside))
            return own_application(user)

        with (
            patch.object(rate_limits, "_admit_redis", return_value=True),
            patch.object(views, "caught_up_replica_reads", recording_block),
            patch.object(views, "_own_application", recording_own_application),
        ):
            response = self.client.post(url, {"action": "redeem"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(seen, [True])
