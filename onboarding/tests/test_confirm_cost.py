"""Onboarding request cost: query, primary-statement and cache-call budgets.

Runs on the normal SQLite test database (unlike
``test_primary_statements.py``, whose cases need PostgreSQL row locks): the
read-replica router is installed with a standby alias the same way, so each
statement is still classified as primary or standby, and ``count_cache_calls``
counts the same public cache API calls that are one Redis round trip each in
production.

Budgets (measured here, SQLite):
* ``POST /onboarding/<action>/`` that mails the link: total 12, of which 9
  route primary (7 on production: the two ``get_bool_setting`` reads use an
  explicit replica alias there and this harness counts them as primary),
  0 cache calls.
* ``POST /onboarding/confirm/<token>/`` for a course visitor (new account):
  total 32, primary 24 (22 on production, same aliasing note), 2 cache calls
  (the account row's own creation pair: no entry can exist for it yet, so
  only the creation pair still drops).
* member confirm (existing account, unverified address) and Slack confirm
  have their own budgets below.

Production evidence (10 Dec 2026): confirm ``dbp_n=19.3`` blends visitor
(creates an account) and member confirms; submit ``dbp_n=6.5``.  The fixes
these budgets pin: the account-resolution query as one UNION of indexed
probes instead of a sequential scan over every account (39 ms on the prod
copy), the questionnaire profile carried in the registration's own profile
write instead of a second ``UPDATE``, and no member-home/leaderboard
invalidation for an account created milliseconds ago (confirm ``cache_n``
14.7 -> ~2).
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
from courses.email_validation import clear_mx_cache
from courses.models import Cohort, Course, CourseRegistration, RegistrationCampaign
from courses.models.email_verification import EmailVerification
from courses.models.learner_profile import LearnerProfile
from onboarding import services
from slack_access.models import Application, MonitorState
from test_support.cache_calls import count_cache_calls

CONFIRM_LINK = re.compile(r"/onboarding/confirm/([^/]+)/")

ANSWERS = {"about_me": "Synthetic data"}
SLACK_PROFILE = {"about_me": "Synthetic data", "public_profile_consent": "on"}
SLACK_JOIN = "/slack?join=1"

#: POST /onboarding/<action>/ that mails the link (SQLite; prod primary is 2 lower).
SUBMIT_BUDGET = 9
SUBMIT_CACHE_BUDGET = 0
#: POST /onboarding/confirm/<token>/ (SQLite; prod primary is 2 lower).
#: The cache budgets count the member-home retirement plus the shared
#: learner-state retirement (its stamps move now and again on commit, so a
#: concurrent render never keeps pre-commit rows).
CONFIRM_COURSE_BUDGET = 24
CONFIRM_COURSE_CACHE_BUDGET = 6
CONFIRM_MEMBER_BUDGET = 19
CONFIRM_MEMBER_CACHE_BUDGET = 10
CONFIRM_SLACK_BUDGET = 25
CONFIRM_SLACK_CACHE_BUDGET = 6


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

    def member(self, email: str, *, verified: bool = True):
        from accounts.models import User

        user = User.objects.create_user(username=email, email=email, password="x-unused-123")
        EmailAddress.objects.create(user=user, email=email, verified=verified, primary=True)
        return user

    def course_submit(self, client: Client, email: str):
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
        return client.post("/onboarding/course/", {"about_me": ANSWERS["about_me"], "email": email})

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
        self.make_campaign()

    def _submit(self, client: Client, email: str):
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

    def test_course_visitor_confirm(self) -> None:
        email = _address("confirm")
        client = Client()
        self.course_submit(client, email)
        response, routed, calls = self.routed(client, self.confirm_path(email), {})
        self.assertEqual(response.status_code, 302)
        self.assertLessEqual(len(routed.primary), CONFIRM_COURSE_BUDGET, routed.describe())
        self.assertLessEqual(calls.total, CONFIRM_COURSE_CACHE_BUDGET, repr(calls))
        registration = CourseRegistration.objects.get(email_normalized=email)
        self.assertTrue(registration.email_confirmed)
        self.assertEqual(
            LearnerProfile.objects.get(user=registration.user).about_me, ANSWERS["about_me"]
        )
        self.assertIsNotNone(EmailVerification.objects.get(email_normalized=email).confirmed_at)

    def test_course_member_confirm(self) -> None:
        email = _address("member")
        client = Client()
        client.force_login(self.member(email, verified=False))
        self.course_submit(client, email)
        response, routed, calls = self.routed(client, self.confirm_path(email), {})
        self.assertEqual(response.status_code, 302)
        self.assertLessEqual(len(routed.primary), CONFIRM_MEMBER_BUDGET, routed.describe())
        self.assertLessEqual(calls.total, CONFIRM_MEMBER_CACHE_BUDGET, repr(calls))
        registration = CourseRegistration.objects.get(email_normalized=email)
        self.assertTrue(registration.email_confirmed)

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
