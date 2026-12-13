"""Onboarding on the primary: confirm 45 -> 24, submit 22 -> 9 (intake 3ce11420).

Production (10 Dec 2026, 04:25-08:25Z) logged a confirming
``/onboarding/confirm/<token>/`` POST at about 45 statements, all on the
primary, and a submit that mails the confirmation link at 21-24 (a Slack
submit that completes at once 29-42).  This harness counts the statements
the way ``courses.tests.test_registration_primary_statements`` does:
autocommit as production, the read-replica router recording where each
statement would go.  Captured before the change in this harness: confirm
course member 44, course visitor 53, Slack visitor 54; submit course member
22, course visitor 17, Slack member at once 47.

On PostgreSQL the counts include the WAL position read for the
read-your-own-writes cookie. The runtime settings are warm here, as on
requests within the production cache's stamp TTL.
"""

from __future__ import annotations

import re
import sys
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import patch

from allauth.account.models import EmailAddress
from community_base.jobs.models import JobIntent
from community_base.mail.models import EmailDelivery
from django.conf import settings
from django.core.cache import cache
from django.core.signing import dumps
from django.db import close_old_connections, connection, connections, transaction
from django.http import HttpResponse
from django.test import Client, RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import include, path, resolve, reverse
from django.utils import timezone

from accounts.models import User
from accounts.services.newsletter_relay import CHECKED_CONSENT_HANDLER
from accounts.tests.test_signin_phases import routed_statements
from core.db_router import READ_YOUR_OWN_WRITES_COOKIE, _reads_replica_until_write
from courses.email_validation import clear_mx_cache
from courses.models import Cohort, Course, CourseRegistration, RegistrationCampaign
from courses.models.email_verification import EmailVerification
from courses.models.learner_profile import LearnerProfile
from courses.services.registration_flow import REGISTRATION_CREATED_HANDLER
from event_registrants.models import CohortSignupEvents
from event_registrants.signup_events import HANDLER as SIGNUP_EVENTS_HANDLER
from onboarding import jobs, services
from onboarding.models import PendingIntent
from onboarding.views import OUTCOME_ENVIRON_KEY
from slack_access.models import (
    Application,
    Decision,
    LinkedInEvidence,
    Membership,
    MonitorState,
    RosterMember,
    SharedLink,
    Suspension,
)
from test_support.cache_calls import count_cache_calls

ANSWERS = {"about_me": "Synthetic data"}
#: The Join Slack form on /slack (AC revisions 4-5) asks only the profile.
SLACK_PROFILE = {"about_me": "Synthetic data", "public_profile_consent": "on"}
SLACK_JOIN = "/slack?join=1"
CONFIRM_LINK = re.compile(r"/onboarding/confirm/([^/]+)/")

#: Confirming course & Slack-member requests at most 5 primary statements on PostgreSQL
#: (Phase 1 lock+confirm+account CTE, Phase 2 write+intent+jobs CTE, session, WAL LSN).
CONFIRM_COURSE_BUDGET = 5
CONFIRM_SLACK_MEMBER_BUDGET = 5
CONFIRM_SLACK_BUDGET = 20
#: Submit that mails the link: locked lookup, single intent+delivery+job CTE,
#: session, WAL LSN (+ 2 cold operational-setting reads from override_settings).
SUBMIT_MAILS_LINK_BUDGET = 6
#: Verified+confirmed course member completing at once: single CTE + session + WAL LSN.
SUBMIT_COURSE_AT_ONCE_BUDGET = 4
#: Wave 21+: graph lock, Slack writes, intent+follow-up CTE, and WAL position.
SUBMIT_SLACK_AT_ONCE_BUDGET = 4
SUBMIT_SLACK_TOTAL_BUDGET = 8
FOLLOWUP_HANDLER = jobs.FOLLOWUP_HANDLER


def _real(statements: list[str]) -> list[str]:
    # SQLite shows the transaction's BEGIN; PostgreSQL's driver opens it implicitly.
    return [sql for sql in statements if sql.strip().upper() != "BEGIN"]


def _relay_settings() -> dict[str, Any]:
    return {**settings.COMMUNITY_BASE, "JOBS_BACKEND": "relay", "RELAY_SUBMIT_ASYNC": True}


def _address(name: str) -> str:
    return f"dev+3ce1-{name}@dtcdev.click"


def _confirm_path(email: str) -> str:
    delivery = EmailDelivery.objects.filter(
        purpose=services.VERIFY_PURPOSE, recipient_email=email
    ).latest("created_at")
    match = CONFIRM_LINK.search(delivery.context_data["confirm_url"])
    assert match is not None
    return reverse("onboarding:confirm", args=[match.group(1)])


def _jobs(handler: str) -> int:
    return JobIntent.objects.filter(handler=handler).count()


class _OnboardingHarness:
    """Course campaign, members and the routed-statement POST helpers."""

    def make_campaign(self) -> None:
        clear_mx_cache()
        mx = patch(
            "courses.email_validation._mx_records_for_domain",
            return_value=[SimpleNamespace(exchange="mx.example.net.", preference=10)],
        )
        mx.start()
        self.addCleanup(mx.stop)  # type: ignore[attr-defined]
        self.addCleanup(clear_mx_cache)  # type: ignore[attr-defined]
        family = Course.objects.create(slug="obp-zoomcamp", title="OBP Zoomcamp")
        self.cohort = Cohort.objects.create(
            course=family,
            slug="obp-zoomcamp-2027",
            title="OBP Zoomcamp 2027",
            description="x",
            year=2027,
            start_date=timezone.localdate() + timedelta(days=40),
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="obp-zoomcamp", title="OBP Zoomcamp", current_course=self.cohort, is_active=True
        )
        self.page = reverse("course_family", args=[family.slug])
        self.action = reverse("registration_campaign", args=[self.campaign.slug])
        # Production's Slack graph lock row exists since the first decision.
        MonitorState.objects.get_or_create(key="graph")

    def routed(self, client: Client, path: str, data: dict[str, str]):
        with (
            override_settings(COMMUNITY_BASE=_relay_settings()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
            patch("core.db_router._postgres", return_value=connection.vendor == "postgresql"),
        ):
            with routed_statements() as routed:
                response = client.post(path, data)
        return response, routed

    def click(self, client: Client, email: str):
        """The emailed link's button, clicked later than the 5 s write pin."""

        client.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)
        return self.routed(client, _confirm_path(email), {})

    def member(self, email: str, *, verified: bool = True) -> User:
        user = User.objects.create_user(username=email, email=email, password="x-unused-123")
        EmailAddress.objects.create(user=user, email=email, verified=verified, primary=True)
        return user

    def course_form(self, email: str) -> dict[str, str]:
        return {
            "page": self.page,
            "email": email,
            "name": "New Person",
            "country": "Germany",
            "role": CourseRegistration.Role.DATA_ENGINEER,
            "accepted_newsletter": "on",
        }

    def course_submit(self, client: Client, email: str, *, member: bool):
        response = client.post(self.action, self.course_form(email))
        assert response["Location"] == "/onboarding/course/", response
        data = dict(ANSWERS) if member else {"email": email, **ANSWERS}
        return self.routed(client, "/onboarding/course/", data)

    def warm(self) -> None:
        """A first full pass fills the per-process caches (campaign, settings, schema)."""

        email = _address("warm")
        client = Client()
        self.course_submit(client, email, member=False)
        self.click(client, email)


@unittest.skipUnless(connection.vendor == "postgresql", "measures PostgreSQL round trips")
class OnboardingPrimaryStatementTests(_OnboardingHarness, TransactionTestCase):
    def setUp(self) -> None:
        cache.clear()
        self.make_campaign()
        self.warm()

    # -- AC2: submits ---------------------------------------------------------

    def assert_no_purge(self, primary: list[str]) -> None:
        # AC4: the submit no longer purges expired intents (the collector's
        # SELECT and its DELETE); only the one locked lookup reads intents.
        intent_reads = [
            sql for sql in primary if sql.startswith('SELECT "onboarding_pendingintent"')
        ]
        self.assertLessEqual(len(intent_reads), 1, intent_reads)
        self.assertFalse([sql for sql in primary if sql.startswith("DELETE")])

    def test_course_member_submit_that_mails_the_link(self) -> None:
        email = _address("member-submit")
        client = Client()
        client.force_login(self.member(email))
        response, routed = self.course_submit(client, email, member=True)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/onboarding/sent/", response["Location"])
        self.assertEqual(response.wsgi_request.META[OUTCOME_ENVIRON_KEY], "link_queued")
        primary = _real(routed.primary)
        self.assertLessEqual(len(primary), SUBMIT_MAILS_LINK_BUDGET, routed.describe())
        self.assert_no_purge(primary)
        standby = [sql for alias, sql in routed.statements if alias == "standby"]
        self.assertLessEqual(len(standby), 4, routed.describe())
        self.assertEqual(sum('"django_session"' in sql for sql in standby), 1)
        self.assertEqual(sum('UPDATE "django_session"' in sql for sql in primary), 1)
        # Session, member state and campaign read the standby before the write.
        self.assertFalse(
            [sql for sql in primary if "django_session" in sql and sql.startswith("SELECT")]
        )
        delivery = EmailDelivery.objects.get(purpose=services.VERIFY_PURPOSE, recipient_email=email)
        self.assertEqual(delivery.state, EmailDelivery.State.PENDING)
        self.assertEqual(
            JobIntent.objects.filter(
                handler=jobs.DELIVER_HANDLER, payload={"delivery_id": str(delivery.pk)}
            ).count(),
            1,
        )
        client.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)
        repeat, routed = self.course_submit(client, email, member=True)
        self.assertEqual(repeat["Location"], response["Location"])
        self.assertFalse(
            [
                sql
                for sql in routed.primary
                if sql.startswith("SELECT") and 'FROM "accounts_user"' in sql
            ],
            routed.describe(),
        )

    def test_visitor_submit_that_mails_the_link(self) -> None:
        email = _address("visitor-submit")
        response, routed = self.course_submit(Client(), email, member=False)
        self.assertEqual(response.status_code, 302)
        primary = _real(routed.primary)
        self.assertLessEqual(len(primary), SUBMIT_MAILS_LINK_BUDGET, routed.describe())
        self.assert_no_purge(primary)

    def test_course_member_submit_completes_at_once(self) -> None:
        CohortSignupEvents.objects.create(cohort=self.cohort)
        email = _address("member-at-once")
        user = self.member(email, verified=True)
        prior = RegistrationCampaign.objects.create(slug="prior-campaign")
        CourseRegistration.objects.create(
            campaign=prior, user=user, email=email, email_confirmed=True
        )
        EmailVerification.objects.create(
            email_normalized=email,
            confirmed_at=timezone.now(),
            confirmed_by="account_link",
        )
        client = Client()
        client.force_login(user)
        response, routed = self.course_submit(client, email, member=True)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.wsgi_request.META[OUTCOME_ENVIRON_KEY], "at_once")
        primary = _real(routed.primary)
        standby = [sql for alias, sql in routed.statements if alias == "standby"]
        self.assertLessEqual(len(standby), 4, routed.describe())
        self.assertTrue(any("reg_row AS (INSERT" in sql for sql in primary), routed.describe())
        self.assertLessEqual(len(primary), SUBMIT_COURSE_AT_ONCE_BUDGET, routed.describe())
        self.assert_course_confirmed(email)

    def test_slack_member_submit_completes_at_once(self) -> None:
        sponsor = Membership.objects.create(
            user=self.member(_address("slack-inviter")),
            slack_user_id="USLACKSPEED",
        )
        for case in ("new", "saved", "invited"):
            with self.subTest(case=case):
                existing_profile = case == "saved"
                user = self.member(_address(f"slack-member-{case}"))
                if existing_profile:
                    LearnerProfile.objects.create(
                        user=user,
                        about_me="Old bio",
                        country="Germany",
                        github_url="https://github.com/slack-synthetic",
                    )
                client = Client()
                client.force_login(user)
                data = {
                    **SLACK_PROFILE,
                    "linkedin_url": "https://www.linkedin.com/in/synthetic-join",
                    "github_url": "",
                }
                if case == "invited":
                    data["invite"] = dumps(sponsor.pk, salt="slack-member-invite")
                # Production normally admits through Redis. The database
                # fallback has its own one-statement regression test.
                with patch("slack_access.rate_limits._admit_redis", return_value=True):
                    response, routed = self.routed(client, SLACK_JOIN, data)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.wsgi_request.META[OUTCOME_ENVIRON_KEY], "at_once")
                primary = _real(routed.primary)
                self.assertLessEqual(len(primary), SUBMIT_SLACK_AT_ONCE_BUDGET, routed.describe())
                self.assertLessEqual(
                    len(_real([sql for _, sql in routed.statements])),
                    SUBMIT_SLACK_TOTAL_BUDGET + (case == "invited"),
                    routed.describe(),
                )
                self.assert_no_purge(primary)
                intent = PendingIntent.objects.get(user=user)
                self.assertIsNotNone(intent.completed_at)
                application = Application.objects.get(user=user)
                self.assertEqual(application.sponsor_id, sponsor.pk if case == "invited" else None)
                self.assertEqual(Decision.objects.get(application=application).action, "apply")
                self.assertTrue(LinkedInEvidence.objects.get(application=application).code)
                self.assertEqual(
                    list(
                        SharedLink.objects.filter(application=application).values_list(
                            "kind", flat=True
                        )
                    ),
                    [] if case == "invited" else ["linkedin"],
                )
                profile = LearnerProfile.objects.get(user=user)
                self.assertEqual(profile.about_me, SLACK_PROFILE["about_me"])
                self.assertEqual(profile.linkedin_url, data["linkedin_url"])
                self.assertFalse(profile.github_url)
                self.assertEqual(profile.country, "Germany" if existing_profile else "")
                self.assertEqual(
                    JobIntent.objects.filter(
                        handler=FOLLOWUP_HANDLER, payload={"intent_id": intent.pk}
                    ).count(),
                    1,
                )
                self.assert_lock_not_held_across_mail(primary)

    @override_settings(SLACK_WORKSPACE_ID="TSPEEDJOIN")
    def test_slack_join_read_budget(self) -> None:
        user = self.member(_address("slack-get"))
        client = Client()
        client.force_login(user)
        record = {"title": "Synthetic Slack", "lead": "Join", "public_path": "/slack"}
        with patch("content.review_views.catalogue.slack_page", return_value=record):
            client.get(SLACK_JOIN)  # Warm page chrome and template loading.
            with routed_statements() as routed:
                response = client.get(SLACK_JOIN)
        self.assertContains(response, 'data-slack-join="form"')
        # With the landing record stubbed: the session, user and panel state.
        self.assertLessEqual(len(routed.statements), 4, routed.describe())
        self.assertFalse(routed.primary, routed.describe())

    def test_slack_repeat_after_a_stale_precheck_does_not_repeat_side_effects(self) -> None:
        from slack_access.services import apply

        user = self.member(_address("slack-stale-repeat"))
        application = apply(user)
        client = Client()
        client.force_login(user)
        with (
            patch.object(services, "member_state", return_value=services.MemberState(True, False)),
            patch("slack_access.rate_limits._admit_redis", return_value=True),
        ):
            response, _ = self.routed(client, SLACK_JOIN, dict(SLACK_PROFILE))
        self.assertEqual(response["Location"], SLACK_JOIN + "#join")
        self.assertFalse(PendingIntent.objects.filter(user=user).exists())
        self.assertFalse(LearnerProfile.objects.filter(user=user).exists())
        self.assertEqual(Decision.objects.filter(application=application).count(), 1)

    @override_settings(SLACK_WORKSPACE_ID="TSPEEDJOIN")
    def test_slack_standby_precheck_cannot_override_new_primary_standing(self) -> None:
        from slack_access import services as slack_services

        lock = slack_services._lock
        for mode in ("revoked", "suspended", "member", "unverified", "inactive"):
            with self.subTest(mode=mode):
                user = self.member(_address(f"slack-stale-{mode}"))
                client = Client()
                client.force_login(user)
                if mode in {"revoked", "suspended", "member"}:
                    membership = Membership.objects.create(
                        user=user,
                        slack_user_id=f"U-{mode}",
                        banned_at=timezone.now() if mode != "member" else None,
                        suspension=Suspension.JOIN_FLOW if mode == "suspended" else "",
                    )
                    RosterMember.objects.create(
                        workspace_id="TSPEEDJOIN",
                        slack_user_id=membership.slack_user_id,
                        membership=membership,
                        slack_state=RosterMember.SlackState.ACTIVE,
                        baseline_validated=True,
                        state_source="roster",
                        state_recorded_at=timezone.now(),
                    )
                elif mode == "unverified":
                    EmailAddress.objects.filter(user=user).update(verified=False)

                def lock_after_account_change(inactive=mode == "inactive", user_id=user.pk):
                    if inactive:
                        User.objects.filter(pk=user_id).update(is_active=False)
                    lock()

                with (
                    patch.object(
                        services, "member_state", return_value=services.MemberState(True, False)
                    ),
                    patch("slack_access.rate_limits._admit_redis", return_value=True),
                    patch.object(slack_services, "_lock", side_effect=lock_after_account_change),
                ):
                    response, _ = self.routed(client, SLACK_JOIN, dict(SLACK_PROFILE))
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.wsgi_request.META[OUTCOME_ENVIRON_KEY], "at_once")
                self.assertFalse(Application.objects.filter(user=user).exists())
                self.assertFalse(LearnerProfile.objects.filter(user=user).exists())

    def assert_lock_not_held_across_mail(self, primary: list[str]) -> None:
        locked = next(
            index for index, sql in enumerate(primary) if "slack_access_monitorstate" in sql
        )
        held = primary[locked:]
        self.assertFalse([sql for sql in held if "cb_mail_" in sql], "\n".join(held))
        job_rows = [sql for sql in held if '"cb_jobs_jobintent"' in sql]
        self.assertEqual(len(job_rows), 1, "\n".join(held))

    # -- AC1: confirms --------------------------------------------------------

    def assert_course_confirmed(self, email: str) -> None:
        registration = CourseRegistration.objects.get(
            campaign=self.campaign, email_normalized=email
        )
        self.assertTrue(registration.email_confirmed)
        self.assertEqual(registration.status, CourseRegistration.Status.APPROVED)
        account = User.objects.get(email=email)
        self.assertTrue(
            EmailAddress.objects.filter(user=account, email=email, verified=True).exists()
        )
        self.assertEqual(LearnerProfile.objects.get(user=account).about_me, ANSWERS["about_me"])
        self.assertTrue(account.newsletter_subscribed)
        self.assertIsNotNone(account.newsletter_consented_at)
        self.assertIsNotNone(EmailVerification.objects.get(email_normalized=email).confirmed_at)
        # The "you're registered" email, the seats and the consent push are
        # each queued exactly once.
        self.assertEqual(
            JobIntent.objects.filter(
                handler=REGISTRATION_CREATED_HANDLER,
                payload__registration_id=registration.pk,
            ).count(),
            1,
        )
        self.assertEqual(
            JobIntent.objects.filter(
                handler=SIGNUP_EVENTS_HANDLER, payload={"registration_id": registration.pk}
            ).count(),
            1,
        )
        self.assertEqual(
            JobIntent.objects.filter(
                handler=CHECKED_CONSENT_HANDLER, payload={"user_id": account.pk}
            ).count(),
            1,
        )

    def test_course_member_confirm(self) -> None:
        CohortSignupEvents.objects.create(cohort=self.cohort)
        email = _address("member-confirm")
        client = Client()
        client.force_login(self.member(email, verified=False))
        self.course_submit(client, email, member=True)
        response, routed = self.click(client, email)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], f"{self.page}#register")
        primary = _real(routed.primary)
        self.assertLessEqual(len(primary), CONFIRM_COURSE_BUDGET, routed.describe())
        self.assert_course_confirmed(email)
        # AC3: the session, the member and the token's intent read the standby.
        standby = [sql for alias, sql in routed.statements if alias == "standby"]
        self.assertLessEqual(len(standby), 3, routed.describe())
        self.assertTrue([sql for sql in standby if "django_session" in sql])
        self.assertTrue([sql for sql in standby if '"onboarding_pendingintent"' in sql])
        # No second lock of the address after the click's own upsert.
        self.assertLessEqual(
            len([sql for sql in primary if '"courses_emailverification"' in sql]),
            1,
            routed.describe(),
        )

    def test_course_signed_out_existing_account_confirm(self) -> None:
        from surveys.models import Survey, SurveyResponse, SurveyVersion

        CohortSignupEvents.objects.create(cohort=self.cohort)
        email = _address("existing-visitor-confirm")
        user = self.member(email, verified=False)
        survey = Survey.objects.create(slug="onboarding-certificate", account_after_submit=True)
        version = SurveyVersion.objects.create(survey=survey, number=1, definition={})
        SurveyResponse.objects.create(
            version=version, user=user, submission_token=uuid.uuid4(), certificate_requested=True
        )
        client = Client()
        self.course_submit(client, email, member=False)
        with patch("surveys.respondents.queue_pending_certificates") as queue_certificate:
            response, routed = self.click(client, email)
        self.assertEqual(response.status_code, 302)
        queue_certificate.assert_called_once_with(user.pk)
        primary = _real(routed.primary)
        self.assertLessEqual(len(primary), CONFIRM_COURSE_BUDGET, routed.describe())
        self.assert_course_confirmed(email)

    def test_confirm_new_campaign_for_returning_learner(self) -> None:
        email = _address("returning-learner")
        user = self.member(email, verified=False)
        EmailAddress.objects.filter(user=user).delete()
        prior = RegistrationCampaign.objects.create(slug="earlier-course")
        CourseRegistration.objects.create(
            campaign=prior, user=user, email=email, email_confirmed=True
        )
        client = Client()
        client.force_login(user)
        self.course_submit(client, email, member=True)
        services._COURSE_PREP_CACHE.clear()

        with count_cache_calls() as calls:
            response, routed = self.click(client, email)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], f"{self.page}#register")
        standby = [sql for alias, sql in routed.statements if alias == "standby"]
        self.assertLessEqual(len(standby), 3, routed.describe())
        self.assertLessEqual(len(_real(routed.primary)), CONFIRM_COURSE_BUDGET, routed.describe())
        self.assertLessEqual(calls.total, 3, repr(calls))
        self.assertTrue(
            any(
                "reg_row AS (INSERT" in sql and "pi_row AS (UPDATE" in sql for sql in routed.primary
            ),
            routed.describe(),
        )
        self.assertEqual(CourseRegistration.objects.filter(user=user).count(), 2)
        self.assertTrue(EmailAddress.objects.get(user=user, email=email).verified)

    def test_suppressed_verify_mail_stays_in_the_intent_write(self) -> None:
        email = _address("suppressed")
        client = Client()
        client.post(self.action, self.course_form(email))
        with patch(
            "course_management.mail_preferences.get_bool_setting", return_value=True
        ) as policy:
            response, routed = self.routed(
                client, "/onboarding/course/", {"email": email, **ANSWERS}
            )
        self.assertEqual(response.status_code, 302)
        policy.assert_called_once_with("relay.transactional_dry_run")
        delivery = EmailDelivery.objects.get(purpose=services.VERIFY_PURPOSE, recipient_email=email)
        self.assertEqual(delivery.state, EmailDelivery.State.SUPPRESSED)
        self.assertEqual(delivery.reason_code, "transactional_dry_run")
        self.assertFalse(
            JobIntent.objects.filter(payload={"delivery_id": str(delivery.pk)}).exists()
        )
        self.assertTrue(
            any(
                "saved_intent AS (INSERT" in sql and "delivery AS (INSERT" in sql
                for sql in routed.primary
            ),
            routed.describe(),
        )

    def test_course_visitor_confirm(self) -> None:
        CohortSignupEvents.objects.create(cohort=self.cohort)
        email = _address("visitor-confirm")
        self.course_submit(Client(), email, member=False)
        # A link opened from the mail app can have a fresh browser session.
        response, routed = self.click(Client(), email)
        self.assertEqual(response.status_code, 302)
        primary = _real(routed.primary)
        self.assertLessEqual(len(primary), CONFIRM_COURSE_BUDGET, routed.describe())
        self.assert_course_confirmed(email)

    def test_course_visitor_confirm_in_the_submitting_browser(self) -> None:
        CohortSignupEvents.objects.create(cohort=self.cohort)
        email = _address("visitor-same-browser")
        client = Client()
        self.course_submit(client, email, member=False)
        response, routed = self.click(client, email)
        self.assertEqual(response.status_code, 302)
        primary = _real(routed.primary)
        self.assertLessEqual(len(primary), CONFIRM_COURSE_BUDGET, routed.describe())
        self.assert_course_confirmed(email)

    def test_confirm_clicked_twice_makes_one_registration_and_one_mail(self) -> None:
        email = _address("twice")
        client = Client()
        self.course_submit(client, email, member=False)
        first, _ = self.click(client, email)
        second, routed = self.click(client, email)
        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 302)
        self.assertEqual(first.wsgi_request.META[OUTCOME_ENVIRON_KEY], "confirmed")
        self.assertEqual(second.wsgi_request.META[OUTCOME_ENVIRON_KEY], "replayed")
        self.assertEqual(CourseRegistration.objects.filter(email_normalized=email).count(), 1)
        registration = CourseRegistration.objects.get(email_normalized=email)
        self.assertEqual(
            JobIntent.objects.filter(
                handler=REGISTRATION_CREATED_HANDLER,
                payload__registration_id=registration.pk,
            ).count(),
            1,
        )
        self.assertFalse([sql for sql in routed.primary if sql.startswith("INSERT")])

    def test_slack_member_confirm(self) -> None:
        """A member whose account address is not verified yet gets the link."""

        email = _address("slack-member-confirm")
        client = Client()
        client.force_login(self.member(email, verified=False))
        self.routed(client, SLACK_JOIN, dict(SLACK_PROFILE))
        response, routed = self.click(client, email)
        self.assertEqual(response.status_code, 302)
        primary = _real(routed.primary)
        self.assertLessEqual(len(primary), CONFIRM_SLACK_MEMBER_BUDGET, routed.describe())
        intent = PendingIntent.objects.get(email_normalized=email)
        self.assertIsNotNone(intent.completed_at)
        self.assertEqual(Application.objects.filter(user__email=email).count(), 1)
        self.assert_lock_not_held_across_mail(primary)

    def test_slack_signed_out_start_confirm(self) -> None:
        """The engine's signed-out Slack start: the click creates the account.

        No page offers a signed-out Slack form any more (AC revisions 4-5);
        the engine still completes such an intent, within the same budget.
        """

        email = _address("slack-confirm")
        client = Client()
        with (
            override_settings(COMMUNITY_BASE=_relay_settings()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
        ):
            services.start_intent(action="slack", email=email, answers=dict(SLACK_PROFILE))
        response, routed = self.click(client, email)
        self.assertEqual(response.status_code, 302)
        primary = _real(routed.primary)
        self.assertLessEqual(len(primary), CONFIRM_SLACK_BUDGET, routed.describe())
        intent = PendingIntent.objects.get(email_normalized=email)
        self.assertIsNotNone(intent.completed_at)
        self.assertEqual(Application.objects.filter(user__email=email).count(), 1)
        self.assertTrue(EmailAddress.objects.filter(user=intent.user, verified=True).exists())
        self.assertEqual(
            LearnerProfile.objects.get(user=intent.user).about_me, SLACK_PROFILE["about_me"]
        )
        self.assert_lock_not_held_across_mail(primary)

    def test_a_token_the_standby_has_not_replayed_is_found_on_the_primary(self) -> None:
        email = _address("lagging")
        client = Client()
        self.course_submit(client, email, member=False)
        path = _confirm_path(email)
        lagging = {"done": False}

        def standby_lags(execute, sql, params, many, context):
            # The standby's first token lookup finds nothing yet.
            if not lagging["done"] and '"onboarding_pendingintent"."token_hash"' in sql:
                lagging["done"] = True
                params = ["0" * 64, *list(params)[1:]]
            return execute(sql, params, many, context)

        client.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)
        with (
            patch.object(services, "_reads_standby", return_value=True),
            connection.execute_wrapper(standby_lags),
        ):
            response = client.post(path)
        self.assertTrue(lagging["done"])
        self.assertEqual(response.status_code, 302)
        self.assertEqual(CourseRegistration.objects.filter(email_normalized=email).count(), 1)

    def test_an_unknown_token_asks_the_primary_before_the_404(self) -> None:
        client = Client()
        path = reverse("onboarding:confirm", args=["unknown-token"])
        with patch.object(services, "_reads_standby", return_value=True):
            response, routed = self.routed(client, path, {})
        self.assertEqual(response.status_code, 404)
        lookups = [
            alias
            for alias, sql in routed.statements
            if '"onboarding_pendingintent"."token_hash"' in sql
        ]
        self.assertEqual(lookups, ["standby", "primary"], routed.describe())

    def test_a_replaced_token_still_on_the_standby_cannot_mutate_the_intent(self) -> None:
        email = _address("old-token")
        client = Client()
        self.course_submit(client, email, member=False)
        old_path = _confirm_path(email)
        old_intent = PendingIntent.objects.get(email_normalized=email)
        services.resend(old_intent, now=timezone.now() + services.RESEND_COOLDOWN)
        with patch.object(services, "intent_for_token", return_value=old_intent):
            for data in ({}, {"action": "resend"}, {"action": "decline"}):
                with self.subTest(data=data):
                    self.assertEqual(client.post(old_path, data).status_code, 404)
        self.assertTrue(PendingIntent.objects.filter(pk=old_intent.pk, completed_at=None).exists())
        response, _ = self.click(client, email)
        self.assertEqual(response.status_code, 302)


class ReplicaRouteNameTests(TestCase):
    """AC3: only the onboarding app's ``start`` and ``confirm`` read the standby."""

    def test_onboarding_routes_read_the_standby_until_they_write(self) -> None:
        factory = RequestFactory()
        for url in (
            "/onboarding/newsletter/",
            "/onboarding/course/",
            "/onboarding/confirm/abc/",
            reverse("onboarding:sent", args=["00000000-0000-0000-0000-000000000000"]),
        ):
            with self.subTest(url=url):
                self.assertTrue(_reads_replica_until_write(factory.post(url)))
        # /onboarding/slack/ is retired (AC revision 5): no route, no standby.
        self.assertFalse(_reads_replica_until_write(factory.post("/onboarding/slack/")))

    def test_another_apps_confirm_route_is_not_affected(self) -> None:
        factory = RequestFactory()
        survey_confirm = reverse("surveys:confirm", args=["a-survey", "a-token"])
        self.assertTrue(survey_confirm.endswith("/confirm/a-token/"))
        self.assertFalse(_reads_replica_until_write(factory.post(survey_confirm)))
        done_url = reverse("onboarding:done", args=["00000000-0000-0000-0000-000000000000"])
        self.assertFalse(_reads_replica_until_write(factory.post(done_url)))

    def test_another_apps_start_route_is_not_affected(self) -> None:
        urlconf = ModuleType("test_unrelated_onboarding_urls")
        urlconf.__dict__["urlpatterns"] = (
            path(
                "other/",
                include(([path("start/", lambda request: HttpResponse(), name="start")], "other")),
            ),
        )
        request = RequestFactory().post("/other/start/")
        with (
            patch.dict(sys.modules, {urlconf.__name__: urlconf}),
            override_settings(ROOT_URLCONF=urlconf.__name__),
        ):
            self.assertEqual(resolve(request.path_info).view_name, "other:start")
            self.assertFalse(_reads_replica_until_write(request))


class OnboardingMailOnceTests(TestCase):
    """Every dedupe keeps its idempotency key: a double send records one email."""

    def test_the_same_email_queued_twice_is_one_delivery_and_one_job(self) -> None:
        def send() -> Any:
            with transaction.atomic():
                return jobs.queue_mail(
                    purpose=services.VERIFY_PURPOSE,
                    to=_address("twice-mail"),
                    context={"action_title": "join", "confirm_url": "https://x.invalid/c/t/"},
                    idempotency_key="onboarding-verify:1:abc",
                    category="account",
                )

        first = send()
        second = send()
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(EmailDelivery.objects.count(), 1)
        self.assertEqual(_jobs(jobs.DELIVER_HANDLER), 1)

    def test_the_followup_job_run_twice_records_one_delivery(self) -> None:
        user = User.objects.create_user(
            username="followup@x.invalid", email=_address("followup"), password="x-unused-123"
        )
        intent = PendingIntent.objects.create(
            action="slack",
            email=user.email,
            email_normalized=user.email,
            user=user,
            token_hash="f" * 64,
            expires_at=timezone.now() + timedelta(days=1),
            completed_at=timezone.now(),
            result_url="/community/slack/",
            result_message="Your request is in.",
        )
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                services._send_followup(intent)
                services._send_followup(intent)
        self.assertEqual(_jobs(FOLLOWUP_HANDLER), 1)
        self.assertEqual(services.send_followup_mail(intent.pk), "sent")
        self.assertEqual(EmailDelivery.objects.filter(purpose=services.FOLLOWUP_PURPOSE).count(), 1)
        delivery = EmailDelivery.objects.get(purpose=services.FOLLOWUP_PURPOSE)
        self.assertEqual(delivery.recipient_email, user.email)
        self.assertEqual(delivery.context_data["result_url"], "")
        self.assertTrue(delivery.context_data["slack_request"])


class PurgeScheduleTests(TestCase):
    """AC4: expired intents are purged by the worker's daily schedule."""

    def test_purge_is_a_worker_schedule(self) -> None:
        from community_base.jobs.registry import registered_schedules

        from core.tests import test_bootstrap_context

        definition = next(d for d in registered_schedules() if d.name == jobs.PURGE_SCHEDULE)
        self.assertEqual(definition.handler, jobs.PURGE_HANDLER)
        result = test_bootstrap_context.BootstrapParserTests().import_deployed_settings(
            "production",
            command=(
                "from website.settings import worker; "
                f"assert {jobs.PURGE_SCHEDULE!r} in worker.WORKER_LOCAL_SCHEDULES"
            ),
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_purge_keeps_open_and_completed_intents(self) -> None:
        now = timezone.now()

        def intent(name: str, *, expired_days: int, completed: bool = False) -> PendingIntent:
            return PendingIntent.objects.create(
                action="slack",
                email=_address(name),
                email_normalized=_address(name),
                token_hash=name.ljust(64, "0"),
                expires_at=now - timedelta(days=expired_days),
                completed_at=now if completed else None,
            )

        stale = intent("stale", expired_days=31)
        resendable = intent("resendable", expired_days=2)
        done = intent("done", expired_days=40, completed=True)
        self.assertEqual(services.purge_expired(now), 1)
        self.assertFalse(PendingIntent.objects.filter(pk=stale.pk).exists())
        self.assertTrue(PendingIntent.objects.filter(pk=resendable.pk).exists())
        self.assertTrue(PendingIntent.objects.filter(pk=done.pk).exists())


def _run_together(callbacks):
    barrier = Barrier(len(callbacks))

    def run(callback):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            try:
                return callback()
            except Exception as error:  # surfaced in the assertion message
                return error
        finally:
            connections["default"].close()

    with ThreadPoolExecutor(max_workers=len(callbacks)) as pool:
        return list(pool.map(run, callbacks))


@unittest.skipUnless(connection.vendor == "postgresql", "needs PostgreSQL row locks")
class ParallelConfirmTests(_OnboardingHarness, TransactionTestCase):
    """AC1: two confirms of one link at the same instant: one registration, one mail."""

    def setUp(self) -> None:
        cache.clear()
        self.make_campaign()

    def test_two_parallel_confirms_make_one_registration_and_one_mail(self) -> None:
        email = _address("parallel")
        self.course_submit(Client(), email, member=False)
        path = _confirm_path(email)

        def click() -> int:
            return Client().post(path).status_code

        statuses = _run_together([click, click])
        self.assertEqual(sorted(statuses, key=str), [302, 302], statuses)
        self.assertEqual(CourseRegistration.objects.filter(email_normalized=email).count(), 1)
        registration = CourseRegistration.objects.get(email_normalized=email)
        self.assertEqual(
            JobIntent.objects.filter(
                handler=REGISTRATION_CREATED_HANDLER,
                payload__registration_id=registration.pk,
            ).count(),
            1,
        )
        self.assertEqual(User.objects.filter(email=email).count(), 1)
