"""Onboarding request cost: query, primary-statement and cache-call budgets.

Runs on the normal SQLite test database (unlike
``test_primary_statements.py``, whose cases need PostgreSQL row locks): the
read-replica router is installed with a standby alias the same way, so each
statement is still classified as primary or standby, and ``count_cache_calls``
counts the same public cache API calls that are one Redis round trip each in
production.

Budgets (measured here, SQLite; ``override_settings`` inside ``routed()`` forces
one cold ``operational_settings`` reload = +2 replica-aliased reads counted as
primary here and +1 standby stamp read, and SQLite emits explicit ``BEGIN``
statements where PostgreSQL opens transactions implicitly):
* ``POST /onboarding/<action>/`` that mails the link: total <= 12, primary <= 9
  (6-7 real primary in production), 0 cache calls.
* ``POST /onboarding/<action>/`` that completes ``at_once`` (signed-in member
  with verified + confirmed address and no saved bio yet): primary <= 14
  (10 real primary; was 22), total <= 18 (13 warm; was 26), 2 cache calls
  (was 10).
* ``POST /onboarding/confirm/<token>/`` for a course visitor (new account):
  total <= 23 (18 warm; was 32), primary <= 20 (16 real SQLite primary, 14 on
  PostgreSQL; was 24), 0 cache calls (was 6).
* ``POST /onboarding/confirm/<token>/`` for a signed-in member (existing
  account) or a signed-out start matching an existing account: total <= 19
  (13-14 warm; was 26-28), primary <= 15-16 (10-12 real primary; was 19-21),
  2 cache calls (one post-commit ``delete_many`` + one ``set_many``; was 10).
* ``POST /onboarding/confirm/<token>/`` for Slack: visitor primary <= 23
  (20 real SQLite primary; was 25), 0 cache calls (was 6); signed-in member
  primary <= 17 (14 real primary; was 19), 2 cache calls (was 8).
"""

from __future__ import annotations

import re
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from allauth.account.models import EmailAddress
from django.core.cache import cache
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.tests.test_signin_phases import routed_statements
from core.ttl_cache import clear_all_ttl_caches
from courses.email_validation import clear_mx_cache
from courses.models import Cohort, Course, CourseRegistration, RegistrationCampaign
from courses.models.email_verification import EmailVerification
from courses.models.learner_profile import LearnerProfile
from onboarding import services
from slack_access.models import Application, MonitorState
from test_support.cache_calls import count_cache_calls

CONFIRM_LINK = re.compile(r"/onboarding/confirm/([^/]+)/")

ANSWERS = {"about_me": "Synthetic data"}
SLACK_PROFILE = {
    "about_me": "Synthetic data",
    "public_profile_consent": "on",
    "rules_guidelines": "on",
    "rules_asking": "on",
    "rules_promotion": "on",
}
SLACK_JOIN = "/community/slack/join/vouch/"

#: POST /onboarding/<action>/ that mails the link (SQLite; prod primary is 3 lower).
SUBMIT_BUDGET = 8
SUBMIT_CACHE_BUDGET = 0
#: POST /onboarding/sent/<uuid>/ resend (SQLite; warm prod primary is 3).
RESEND_BUDGET = 12
RESEND_TOTAL_BUDGET = 15
#: POST /onboarding/<action>/ completing at once for a verified member.
SUBMIT_AT_ONCE_BUDGET = 10
SUBMIT_AT_ONCE_TOTAL_BUDGET = 14
SUBMIT_AT_ONCE_CACHE_BUDGET = 2
#: POST /onboarding/confirm/<token>/ (SQLite; includes 2 cold operational-setting
#: reads + SQLite BEGIN; prod primary is 3-4 lower on PostgreSQL).
#: Post-commit batched member-home retirement (one ``delete_many``) plus
#: learner-state stamp retirement (one ``set_many``) = 2 cache calls for an
#: existing account, and 0 cache calls when the click creates the account.
CONFIRM_COURSE_BUDGET = 17
CONFIRM_COURSE_TOTAL_BUDGET = 20
CONFIRM_COURSE_CACHE_BUDGET = 0
CONFIRM_MEMBER_BUDGET = 13
CONFIRM_MEMBER_TOTAL_BUDGET = 17
CONFIRM_MEMBER_CACHE_BUDGET = 2
CONFIRM_EXISTING_VISITOR_BUDGET = 14
CONFIRM_EXISTING_VISITOR_TOTAL_BUDGET = 17
CONFIRM_EXISTING_VISITOR_CACHE_BUDGET = 2
CONFIRM_SLACK_BUDGET = 21
CONFIRM_SLACK_CACHE_BUDGET = 0
CONFIRM_SLACK_MEMBER_BUDGET = 16
CONFIRM_SLACK_MEMBER_CACHE_BUDGET = 2


def _address(name: str) -> str:
    return f"dev+cost-{name}@dtcdev.click"


def _relay_settings():
    from django.conf import settings

    return {**settings.COMMUNITY_BASE, "JOBS_BACKEND": "relay", "RELAY_SUBMIT_ASYNC": True}


class _OnboardingCostHarness:
    def make_campaign(self) -> None:
        clear_mx_cache()
        mx = patch(
            "courses.email_validation._mx_records_for_domain",
            return_value=[SimpleNamespace(exchange="mx.example.net.", preference=10)],
        )
        mx.start()
        self.addCleanup(mx.stop)  # type: ignore[attr-defined]
        self.addCleanup(clear_mx_cache)  # type: ignore[attr-defined]
        family = Course.objects.create(slug="obp-cost-zoomcamp", title="OBP Cost Zoomcamp")
        self.cohort = Cohort.objects.create(
            course=family,
            slug="obp-cost-zoomcamp-2027",
            title="OBP Cost Zoomcamp 2027",
            description="x",
            year=2027,
            start_date=timezone.localdate() + timedelta(days=40),
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="obp-cost-zoomcamp",
            title="OBP Cost Zoomcamp",
            current_course=self.cohort,
            is_active=True,
        )
        self.page = reverse("course_family", args=[family.slug])
        self.action = reverse("registration_campaign", args=[self.campaign.slug])
        MonitorState.objects.get_or_create(key="graph")

    def routed(self, client: Client, path: str, data: dict[str, str]):
        with (
            override_settings(COMMUNITY_BASE=_relay_settings()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
            patch("core.db_router._postgres", return_value=False),
            routed_statements() as routed,
            count_cache_calls() as calls,
        ):
            response = client.post(path, data)
        return response, routed, calls

    def member(self, email: str, *, verified: bool = True, confirmed: bool = False):
        from accounts.models import User

        user = User.objects.create_user(username=email, email=email, password="x-unused-123")
        EmailAddress.objects.create(user=user, email=email, verified=verified, primary=True)
        if confirmed:
            EmailVerification.objects.create(
                email_normalized=email,
                confirmed_at=timezone.now(),
                confirmed_by="account_link",
            )
        return user

    def seed_course_carry(self, client: Client, email: str) -> None:
        client.post(
            self.action,
            {
                "page": self.page,
                "email": email,
                "name": "New Person",
                "country": "Germany",
                "role": CourseRegistration.Role.DATA_ENGINEER,
                "accepted_newsletter": "on",
            },
        )

    def course_submit(self, client: Client, email: str, *, signed_in: bool = False):
        self.seed_course_carry(client, email)
        payload = {"about_me": ANSWERS["about_me"]}
        if not signed_in:
            payload["email"] = email
        return client.post("/onboarding/course/", payload)

    def confirm_path(self, email: str) -> str:
        from community_base.mail.models import EmailDelivery

        delivery = EmailDelivery.objects.filter(
            purpose=services.VERIFY_PURPOSE, recipient_email=email
        ).latest("created_at")
        match = CONFIRM_LINK.search(delivery.context_data["confirm_url"])
        assert match is not None
        return reverse("onboarding:confirm", args=[match.group(1)])


class OnboardingCostTests(_OnboardingCostHarness, TransactionTestCase):
    def setUp(self) -> None:
        cache.clear()
        clear_all_ttl_caches()
        self.addCleanup(clear_all_ttl_caches)
        self.make_campaign()

    def _submit(self, client: Client, email: str):
        self.seed_course_carry(client, email)
        return self.routed(
            client, "/onboarding/course/", {"about_me": ANSWERS["about_me"], "email": email}
        )

    def test_course_visitor_submit_mails_the_link(self) -> None:
        email = _address("submit")
        response, routed, calls = self._submit(Client(), email)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/onboarding/sent/", response["Location"])
        self.assertLessEqual(len(routed.primary), SUBMIT_BUDGET, routed.describe())
        self.assertLessEqual(calls.total, SUBMIT_CACHE_BUDGET, repr(calls))

    def test_course_member_submit_at_once(self) -> None:
        email = _address("member-at-once")
        client = Client()
        client.force_login(self.member(email, verified=True, confirmed=True))
        self.seed_course_carry(client, email)
        # Warm the per-worker campaign prep TTL cache via one prior request.
        self.course_submit(Client(), _address("warm"))
        client.cookies.pop("_dtc_rw", None)
        response, routed, calls = self.routed(
            client, "/onboarding/course/", {"about_me": ANSWERS["about_me"]}
        )
        self.assertEqual(response.status_code, 302)
        self.assertLessEqual(len(routed.primary), SUBMIT_AT_ONCE_BUDGET, routed.describe())
        self.assertLessEqual(len(routed.statements), SUBMIT_AT_ONCE_TOTAL_BUDGET, routed.describe())
        self.assertLessEqual(calls.total, SUBMIT_AT_ONCE_CACHE_BUDGET, repr(calls))
        registration = CourseRegistration.objects.get(email_normalized=email)
        self.assertTrue(registration.email_confirmed)
        self.assertEqual(
            LearnerProfile.objects.get(user=registration.user).about_me, ANSWERS["about_me"]
        )

    def test_course_visitor_confirm(self) -> None:
        email = _address("confirm")
        client = Client()
        self.course_submit(client, email)
        client.cookies.pop("_dtc_rw", None)
        response, routed, calls = self.routed(client, self.confirm_path(email), {})
        self.assertEqual(response.status_code, 302)
        self.assertLessEqual(len(routed.primary), CONFIRM_COURSE_BUDGET, routed.describe())
        self.assertLessEqual(len(routed.statements), CONFIRM_COURSE_TOTAL_BUDGET, routed.describe())
        self.assertLessEqual(calls.total, CONFIRM_COURSE_CACHE_BUDGET, repr(calls))
        # Newsletter consent and initial last_login are folded into the new
        # User INSERT (no follow-up UPDATE on accounts_user).
        user_updates = [sql for sql in routed.primary if sql.startswith('UPDATE "accounts_user"')]
        self.assertEqual(user_updates, [], routed.describe())
        # Registration and newsletter jobs are coalesced into one INSERT in one
        # transaction (no second BEGIN/COMMIT transaction).
        job_inserts = [sql for sql in routed.primary if '"cb_jobs_jobintent"' in sql]
        self.assertEqual(len(job_inserts), 1, routed.describe())
        begins = [sql for sql in routed.primary if sql.strip().upper() == "BEGIN"]
        self.assertLessEqual(len(begins), 1, routed.describe())
        registration = CourseRegistration.objects.get(email_normalized=email)
        self.assertTrue(registration.email_confirmed)
        assert registration.user is not None
        self.assertIsNotNone(registration.user.last_login)
        self.assertTrue(registration.user.newsletter_subscribed)
        self.assertEqual(
            LearnerProfile.objects.get(user=registration.user).about_me, ANSWERS["about_me"]
        )
        self.assertIsNotNone(EmailVerification.objects.get(email_normalized=email).confirmed_at)

    def test_course_member_confirm(self) -> None:
        email = _address("member")
        client = Client()
        client.force_login(self.member(email, verified=False))
        self.course_submit(client, email, signed_in=True)
        client.cookies.pop("_dtc_rw", None)
        response, routed, calls = self.routed(client, self.confirm_path(email), {})
        self.assertEqual(response.status_code, 302)
        self.assertLessEqual(len(routed.primary), CONFIRM_MEMBER_BUDGET, routed.describe())
        self.assertLessEqual(len(routed.statements), CONFIRM_MEMBER_TOTAL_BUDGET, routed.describe())
        self.assertLessEqual(calls.total, CONFIRM_MEMBER_CACHE_BUDGET, repr(calls))
        # No redundant LearnerProfile SELECT, Enrollment rescan, or CourseRegistration pre-read.
        self.assertFalse(
            [sql for sql in routed.primary if sql.startswith('SELECT "courses_learnerprofile"')],
            routed.describe(),
        )
        self.assertFalse(
            [sql for sql in routed.primary if "display_public_profile" in sql],
            routed.describe(),
        )
        registration = CourseRegistration.objects.get(email_normalized=email)
        self.assertTrue(registration.email_confirmed)

    def test_course_oauth_verified_member_submits_at_once_without_rewriting_proof(self) -> None:
        email = _address("oauth-member")
        client = Client()
        client.force_login(self.member(email, verified=True, confirmed=False))
        self.seed_course_carry(client, email)
        self.course_submit(Client(), _address("warm-oauth"))
        client.cookies.pop("_dtc_rw", None)
        response, routed, calls = self.routed(
            client, "/onboarding/course/", {"about_me": ANSWERS["about_me"]}
        )
        self.assertEqual(response.status_code, 302)
        self.assertNotIn("/onboarding/sent/", response["Location"])
        self.assertTrue(CourseRegistration.objects.get(email_normalized=email).email_confirmed)
        self.assertLessEqual(len(routed.primary), SUBMIT_AT_ONCE_BUDGET, routed.describe())
        self.assertLessEqual(len(routed.statements), SUBMIT_AT_ONCE_TOTAL_BUDGET, routed.describe())
        self.assertLessEqual(calls.total, SUBMIT_AT_ONCE_CACHE_BUDGET, repr(calls))
        self.assertFalse(
            [sql for sql in routed.primary if sql.startswith('UPDATE "account_emailaddress"')],
            routed.describe(),
        )

    def test_course_signed_out_existing_account_confirm(self) -> None:
        email = _address("existing-visitor")
        self.member(email, verified=False)
        client = Client()
        self.course_submit(client, email)
        client.cookies.pop("_dtc_rw", None)
        response, routed, calls = self.routed(client, self.confirm_path(email), {})
        self.assertEqual(response.status_code, 302)
        self.assertLessEqual(
            len(routed.primary), CONFIRM_EXISTING_VISITOR_BUDGET, routed.describe()
        )
        self.assertLessEqual(
            len(routed.statements), CONFIRM_EXISTING_VISITOR_TOTAL_BUDGET, routed.describe()
        )
        self.assertLessEqual(calls.total, CONFIRM_EXISTING_VISITOR_CACHE_BUDGET, repr(calls))
        self.assertFalse(
            [
                sql
                for sql in routed.primary
                if sql.lstrip().startswith("SELECT")
                and "surveys_surveyresponse" in sql
                and "FOR UPDATE" in sql
            ],
            routed.describe(),
        )

    def test_slack_visitor_confirm(self) -> None:
        email = _address("slack")
        client = Client()
        with (
            override_settings(COMMUNITY_BASE=_relay_settings()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
        ):
            services.start_intent(action="slack", email=email, answers=dict(SLACK_PROFILE))
        response, routed, calls = self.routed(client, self.confirm_path(email), {})
        self.assertEqual(response.status_code, 302)
        self.assertLessEqual(len(routed.primary), CONFIRM_SLACK_BUDGET, routed.describe())
        self.assertLessEqual(calls.total, CONFIRM_SLACK_CACHE_BUDGET, repr(calls))
        self.assertEqual(Application.objects.filter(user__email=email).count(), 1)
        self.assertEqual(
            LearnerProfile.objects.get(user__email=email).about_me, SLACK_PROFILE["about_me"]
        )

    def test_slack_member_confirm_and_replay_cost(self) -> None:
        email = _address("slack-member")
        client = Client()
        member = self.member(email, verified=False)
        client.force_login(member)
        # The vouch page opens a request only for a community profile with a
        # bio (#670); the submit's stray profile keys are never read there.
        LearnerProfile.objects.create(user=member, about_me=SLACK_PROFILE["about_me"])
        with (
            override_settings(COMMUNITY_BASE=_relay_settings()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
        ):
            client.post(SLACK_JOIN, dict(SLACK_PROFILE))
        client.cookies.pop("_dtc_rw", None)
        confirm_url = self.confirm_path(email)
        response, routed, calls = self.routed(client, confirm_url, {})
        self.assertEqual(response.status_code, 302)
        self.assertLessEqual(len(routed.primary), CONFIRM_SLACK_MEMBER_BUDGET, routed.describe())
        self.assertLessEqual(calls.total, CONFIRM_SLACK_MEMBER_CACHE_BUDGET, repr(calls))
        # Same browser already remembered this intent on submit: no session write on confirm.
        self.assertFalse(
            [sql for sql in routed.primary if 'UPDATE "django_session"' in sql],
            routed.describe(),
        )
        # Replaying the confirm link performs 0 primary statements and 0 cache calls.
        client.cookies.pop("_dtc_rw", None)
        replay, replay_routed, replay_calls = self.routed(client, confirm_url, {})
        self.assertEqual(replay.status_code, 302)
        self.assertEqual(replay_routed.primary, [], replay_routed.describe())
        self.assertEqual(replay_calls.total, 0, repr(replay_calls))

    def test_sent_resend_cost_and_no_mail_preselect(self) -> None:
        from onboarding.models import PendingIntent

        email = _address("resend-cost")
        client = Client()
        self.course_submit(client, email)
        intent = PendingIntent.objects.get(email_normalized=email)
        PendingIntent.objects.filter(pk=intent.pk).update(
            last_sent_at=timezone.now() - timedelta(seconds=120)
        )
        client.cookies.pop("_dtc_rw", None)
        response, routed, _calls = self.routed(
            client, reverse("onboarding:sent", args=[intent.public_id]), {}
        )
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(routed.primary), RESEND_BUDGET, routed.describe())
        self.assertLessEqual(len(routed.statements), RESEND_TOTAL_BUDGET, routed.describe())
        # Session and initial intent lookup read the standby; no pre-SELECT on
        # cb_mail_emaildelivery and no post-write refresh_from_db().
        self.assertFalse(
            [sql for sql in routed.primary if 'SELECT "cb_mail_emaildelivery"' in sql],
            routed.describe(),
        )
        primary_intent_reads = [
            sql for sql in routed.primary if sql.startswith('SELECT "onboarding_pendingintent"')
        ]
        self.assertEqual(len(primary_intent_reads), 1, routed.describe())

    def test_set_many_pickled_coalesces_all_post_commit_invalidations_into_one_call(self) -> None:
        """Redis ``set_many_pickled`` flushes member-home + stamps + generations in 1 call."""

        import pickle

        from django.db import transaction

        from core.ttl_cache import SharedTTLCache
        from courses.services import learner_state, member_home_cache
        from courses.views import course_leaderboard_breakdown

        user = self.member(_address("batch-pickled"), verified=True)
        shared_cache: SharedTTLCache[str, str] = SharedTTLCache(
            "test-onb-batch-gen", ttl_seconds=60.0
        )
        batches: list[dict[str, tuple[bytes, int]]] = []

        def fake_set_many_pickled(entries: dict[str, tuple[bytes, int]]) -> bool:
            batches.append(dict(entries))
            return True

        from django.core.cache import caches

        default_cache = caches["default"]
        with (
            patch.object(
                default_cache,
                "set_many_pickled",
                side_effect=fake_set_many_pickled,
                create=True,
            ),
            count_cache_calls() as calls,
        ):
            services._begin_cache_batch()
            try:
                with transaction.atomic():
                    member_home_cache.forget_member_home(user.pk)
                    learner_state.bump_learner_state(user_ids=[user.pk], emails=[user.email])
                    course_leaderboard_breakdown.invalidate_learner_profile_breakdown_cache(user.pk)
                    shared_cache.clear()
                    # Nothing is flushed to Redis before transaction commit.
                    self.assertEqual(len(batches), 0)
                    self.assertEqual(calls.total, 0)
            finally:
                services._flush_cache_batch()

        self.assertEqual(calls.total, 0, repr(calls))
        self.assertEqual(len(batches), 1)
        payload = batches[0]
        home_key = member_home_cache.member_home_key(user.pk)
        self.assertIn(home_key, payload)
        self.assertIsNone(pickle.loads(payload[home_key][0]))
        self.assertEqual(payload[home_key][1], 1)
        self.assertIn(f"learner-state:user:{user.pk}", payload)
        self.assertIn(f"learner-state:email:{user.email}", payload)
        self.assertIn(f"leaderboard_profile_version:{user.pk}", payload)
        self.assertIn(shared_cache._generation_key(), payload)
