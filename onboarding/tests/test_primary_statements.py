"""PostgreSQL onboarding budgets. The historical baseline below predates batching.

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
    RulesAcknowledgement,
    SharedLink,
    Suspension,
)
from test_support.cache_calls import count_cache_calls

ANSWERS = {"about_me": "Synthetic data"}
# Only the vouch method asks to share the existing community profile.
SLACK_RULES = {
    "rules_guidelines": "on",
    "rules_asking": "on",
    "rules_promotion": "on",
}
SLACK_LINKEDIN = "/community/slack/join/linkedin/"
SLACK_VOUCH = "/community/slack/join/vouch/"
CONFIRM_LINK = re.compile(r"/onboarding/confirm/([^/]+)/")

#: Confirming course & Slack-member requests at most 4 primary statements on PostgreSQL
#: (new visitor course confirm is 3: single confirm+register CTE, login session CTE, WAL LSN;
#: member / existing-account confirm is 4: Phase 1 CTE, Phase 2 CTE, session/WAL LSN).
CONFIRM_COURSE_BUDGET = 4
CONFIRM_COURSE_VISITOR_BUDGET = 3
CONFIRM_SLACK_MEMBER_BUDGET = 4
CONFIRM_SLACK_BUDGET = 5
#: Submit that mails the link: single locked-lookup+intent+delivery+job+session CTE + WAL LSN
#: (2 primary warm; + 2 cold operational-setting reads when override_settings runs inside routed()).
SUBMIT_MAILS_LINK_BUDGET = 4
SUBMIT_MAILS_LINK_WARM_BUDGET = 2
#: Verified+confirmed course member completing at once: single CTE + session + WAL LSN.
SUBMIT_COURSE_AT_ONCE_BUDGET = 3
#: The graph lock, the rules-acknowledgement INSERT and the Slack request +
#: profile + intent + follow-up CTE in one round trip, then the WAL position
#: (intake 9d9d2331: was 4 -- the lock and the acknowledgement on their own).
SUBMIT_SLACK_AT_ONCE_BUDGET = 2
#: Plus the standby's session, user and one ``member_state`` read.
SUBMIT_SLACK_TOTAL_BUDGET = 5
FOLLOWUP_HANDLER = jobs.FOLLOWUP_HANDLER


def _real(statements: list[str]) -> list[str]:
    # SQLite shows the transaction's BEGIN; PostgreSQL's driver opens it implicitly.
    return [sql for sql in statements if sql.strip().upper() != "BEGIN"]


def _steady(statements: list[str]) -> list[str]:
    """Exclude single-DB ``routed_statements()`` cold ``runtime_config`` / template reloads."""

    return [
        sql
        for sql in _real(statements)
        if '"cb_config_setting"' not in sql
        and '"core_operationalsetting"' not in sql
        and '"core_mailtemplatepublication"' not in sql
    ]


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
    cache_calls: Any = None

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
        client.force_login(self.member(email, verified=False))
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

    def test_cold_signed_course_post_reads_mail_policy_in_member_query(self) -> None:
        from community_base.config.models import Setting

        from core.models import MailTemplatePublication, OperationalSetting
        from core.runtime_config import reset_runtime_settings_cache
        from core.ttl_cache import clear_all_ttl_caches

        key = "relay.transactional_dry_run"
        OperationalSetting.objects.create(
            key=key, value_type="boolean", value=False, source="admin_api"
        )
        Setting.objects.create(key=key, value_type="boolean", value=True, source="admin_api")
        MailTemplatePublication.objects.update_or_create(
            key=services.VERIFY_PURPOSE, defaults={"version": 17}
        )
        email = _address("member-suppressed")
        client = Client()
        client.force_login(self.member(email, verified=False))
        client.post(self.action, self.course_form(email))
        clear_all_ttl_caches()
        reset_runtime_settings_cache()
        response, routed = self.routed(client, "/onboarding/course/", dict(ANSWERS))
        self.assertEqual(response.status_code, 302)
        self.assertLessEqual(
            len(_real([sql for _, sql in routed.statements])), 5, routed.describe()
        )
        delivery = EmailDelivery.objects.get(purpose=services.VERIFY_PURPOSE, recipient_email=email)
        self.assertEqual(delivery.state, EmailDelivery.State.SUPPRESSED)
        self.assertEqual(delivery.reason_code, "transactional_dry_run")
        self.assertEqual(delivery.template_version, 17)
        self.assertFalse(
            JobIntent.objects.filter(payload={"delivery_id": str(delivery.pk)}).exists()
        )

    def test_cold_link_post_including_replay_and_commit_position(self) -> None:
        from core import db_router
        from core.runtime_config import reset_runtime_settings_cache
        from core.ttl_cache import clear_all_ttl_caches

        for signed in (True, False):
            with self.subTest(signed=signed):
                email = _address("replay-Member" if signed else "replay-visitor")
                client = Client()
                if signed:
                    client.force_login(self.member(email, verified=False))
                client.post(self.action, self.course_form(email))
                client.cookies[READ_YOUR_OWN_WRITES_COOKIE] = "16-B374D848"
                db_router.reset_verified_replay_lsn()
                clear_all_ttl_caches()
                reset_runtime_settings_cache()
                data = dict(ANSWERS) if signed else {"email": email, **ANSWERS}
                # Running the actual replay query against the test primary returns
                # NULL, exercising the conservative primary fallback as well.
                with patch.object(
                    db_router, "connections", {"default": connection, "replica": connection}
                ):
                    response, routed = self.routed(client, "/onboarding/course/", data)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.wsgi_request.META[OUTCOME_ENVIRON_KEY], "link_queued")
                statements = _real([sql for _, sql in routed.statements])
                self.assertTrue(any("pg_last_wal_replay_lsn" in sql for sql in statements))
                self.assertTrue(any("pg_current_wal_lsn" in sql for sql in statements))
                self.assertLessEqual(len(statements), 5, routed.describe())
                delivery = EmailDelivery.objects.get(
                    purpose=services.VERIFY_PURPOSE, recipient_email=email.lower()
                )
                self.assertEqual(delivery.context_data["action_title"], "register for OBP Zoomcamp")

    def test_changed_campaign_rejected_before_delivery(self) -> None:
        for signed in (True, False):
            with self.subTest(signed=signed):
                email = _address("closed-member" if signed else "closed-visitor")
                client = Client()
                if signed:
                    client.force_login(self.member(email))
                self.campaign.is_active = True
                self.campaign.save(update_fields=["is_active"])
                client.post(self.action, self.course_form(email))
                self.campaign.is_active = False
                self.campaign.save(update_fields=["is_active"])
                data = dict(ANSWERS) if signed else {"email": email, **ANSWERS}
                response, _ = self.routed(client, "/onboarding/course/", data)
                self.assertEqual(response.status_code, 200)
                self.assertFalse(EmailDelivery.objects.filter(recipient_email=email).exists())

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

    def test_cold_immediate_course_post(self) -> None:
        from community_base.config.models import Setting

        from core import db_router
        from core.models import OperationalSetting
        from core.runtime_config import reset_runtime_settings_cache
        from core.ttl_cache import clear_all_ttl_caches
        from course_management.observability.events import event_schema_version

        key = "observability.event_schema_version"
        OperationalSetting.objects.create(
            key=key, value_type="string", value="2", source="admin_api"
        )
        Setting.objects.create(key=key, value_type="string", value="3", source="admin_api")
        CohortSignupEvents.objects.create(cohort=self.cohort)
        email = _address("cold-at-once")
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
        client.post(self.action, self.course_form(email))
        clear_all_ttl_caches()
        reset_runtime_settings_cache()
        db_router.reset_verified_replay_lsn()
        client.cookies[READ_YOUR_OWN_WRITES_COOKIE] = "16-B374D848"
        with patch.object(db_router, "connections", {"default": connection, "replica": connection}):
            response, routed = self.routed(client, "/onboarding/course/", dict(ANSWERS))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.wsgi_request.META[OUTCOME_ENVIRON_KEY], "at_once")
        statements = _real([sql for _, sql in routed.statements])
        self.assertLessEqual(len(statements), 5, routed.describe())
        self.assertTrue(any("pg_last_wal_replay_lsn" in sql for sql in statements))
        self.assertTrue(any("pg_current_wal_insert_lsn" in sql for sql in statements))
        with self.assertNumQueries(0):
            self.assertEqual(event_schema_version(), "3")
        self.assert_course_confirmed(email)

    def test_slack_member_submit_completes_at_once(self) -> None:
        sponsor = Membership.objects.create(
            user=self.member(_address("slack-inviter")),
            slack_user_id="USLACKSPEED",
        )
        for case in ("new", "saved", "invited"):
            with self.subTest(case=case):
                existing_profile = case != "new"
                user = self.member(_address(f"slack-member-{case}"))
                if existing_profile:
                    LearnerProfile.objects.create(
                        user=user,
                        about_me="Old bio",
                        linkedin_url="https://www.linkedin.com/in/synthetic-join",
                        country="Germany",
                        github_url="https://github.com/slack-synthetic",
                    )
                client = Client()
                client.force_login(user)
                data = dict(SLACK_RULES)
                if existing_profile:
                    data["public_profile_consent"] = "on"
                if case == "invited":
                    data["invite"] = dumps(sponsor.pk, salt="slack-member-invite")
                # Production normally admits through Redis. The database
                # fallback has its own one-statement regression test.
                with patch("slack_access.rate_limits._admit_redis", return_value=True):
                    response, routed = self.routed(
                        client, SLACK_VOUCH if existing_profile else SLACK_LINKEDIN, data
                    )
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
                self.assertCountEqual(
                    list(
                        SharedLink.objects.filter(application=application).values_list(
                            "kind", flat=True
                        )
                    ),
                    ["linkedin", "github"] if existing_profile else [],
                )
                if existing_profile:
                    profile = LearnerProfile.objects.get(user=user)
                    self.assertEqual(profile.about_me, "Old bio")
                    self.assertEqual(
                        profile.linkedin_url, "https://www.linkedin.com/in/synthetic-join"
                    )
                    self.assertEqual(application.vouch_bio, profile.about_me)
                    self.assertIsNotNone(application.vouch_profile_consented_at)
                    self.assertEqual(profile.github_url, "https://github.com/slack-synthetic")
                    self.assertEqual(profile.country, "Germany")
                else:
                    self.assertFalse(LearnerProfile.objects.filter(user=user).exists())
                self.assertEqual(
                    JobIntent.objects.filter(
                        handler=FOLLOWUP_HANDLER, payload={"intent_id": intent.pk}
                    ).count(),
                    1,
                )
                self.assert_lock_not_held_across_mail(primary)

    def _slack_join(self, name: str) -> tuple[HttpResponse, Any, User]:
        """A verified member's at-once Join Slack POST; ``self.cache_calls`` counts only it."""

        user = self.member(_address(name))
        client = Client()
        client.force_login(user)
        data = dict(SLACK_RULES)
        with (
            patch("slack_access.rate_limits._admit_redis", return_value=True) as admit,
            count_cache_calls() as self.cache_calls,
        ):
            response, routed = self.routed(client, SLACK_LINKEDIN, data)
        # The rate-limit admission: the request's one other Redis round trip.
        self.assertEqual(admit.call_count, 1)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.wsgi_request.META[OUTCOME_ENVIRON_KEY], "at_once")
        return response, routed, user

    def test_slack_at_once_sends_the_graph_lock_with_the_writes(self) -> None:
        """Intake 9d9d2331: lock + writes in one primary round trip, then the WAL position.

        The standby reads are the session, the user and one ``member_state``
        (``submit``'s; ``start_intent`` reuses it rather than reading again).
        """

        self._slack_join("slack-batch-warm")
        _, routed, user = self._slack_join("slack-batch")
        primary = _real(routed.primary)
        self.assertEqual(len(primary), SUBMIT_SLACK_AT_ONCE_BUDGET, routed.describe())
        batch, wal = primary
        self.assertIn("pg_current_wal_lsn", wal)
        lock_at = batch.index('FROM "slack_access_monitorstate"')
        self.assertIn("FOR UPDATE;", batch[lock_at:])
        writes_at = batch.index("WITH ", lock_at)
        self.assertLess(batch.index("FOR UPDATE;", lock_at), writes_at)
        self.assertIn('INSERT INTO "slack_access_application"', batch[writes_at:])
        # The rules acknowledgement rides the batch: after the lock, before the CTE.
        ack_at = batch.index('INSERT INTO "slack_access_rulesacknowledgement"')
        self.assertLess(lock_at, ack_at)
        self.assertLess(ack_at, writes_at)
        self.assertTrue(RulesAcknowledgement.objects.filter(user=user).exists())
        self.assertIn('"onboarding_pendingintent"', batch[writes_at:])
        standby = [sql for alias, sql in routed.statements if alias == "standby"]
        self.assertEqual(
            sum('"onboarding_pendingintent"' in sql for sql in standby), 1, routed.describe()
        )
        self.assertLessEqual(len(routed.statements), SUBMIT_SLACK_TOTAL_BUDGET, routed.describe())
        # Without the production backend's one-trip ``set_many_pickled``: the
        # batched invalidations are one ``delete_many`` and one ``set_many``.
        self.assertEqual(
            sorted(self.cache_calls.calls),
            ["default.delete_many", "default.set_many"],
            self.cache_calls,
        )
        self.assertTrue(Application.objects.filter(user=user).exists())

    def test_rules_acknowledgement_survives_a_rolled_back_batch(self) -> None:
        """The acknowledgement rode a batch whose transaction rolled back: written on its own."""

        from django.core.exceptions import ValidationError

        from onboarding import pg_writes

        user = self.member(_address("slack-ack-rollback"))
        client = Client()
        client.force_login(user)
        sent: list[str] = []
        fetch = pg_writes._fetch_under_graph_lock

        def fetch_then_fail(cursor: Any, graph_lock: Any, sql: str, params: list[Any]) -> Any:
            fetch(cursor, graph_lock, sql, params)
            sent.append(graph_lock.sql)
            raise ValidationError("synthetic failure after the batch")

        with (
            patch("slack_access.rate_limits._admit_redis", return_value=True),
            patch.object(pg_writes, "_fetch_under_graph_lock", fetch_then_fail),
        ):
            response = client.post(SLACK_LINKEDIN, dict(SLACK_RULES))
        # The form again, with the error.
        self.assertContains(response, "synthetic failure after the batch")
        self.assertIn("slack_access_rulesacknowledgement", sent[0])
        self.assertFalse(Application.objects.filter(user=user).exists())
        self.assertTrue(RulesAcknowledgement.objects.filter(user=user).exists())

    def test_slack_at_once_creates_a_missing_graph_lock_row_in_the_same_batch(self) -> None:
        self._slack_join("slack-row-warm")
        MonitorState.objects.filter(key="graph").delete()
        _, routed, user = self._slack_join("slack-row")
        self.assertEqual(len(_real(routed.primary)), SUBMIT_SLACK_AT_ONCE_BUDGET, routed.describe())
        self.assertTrue(MonitorState.objects.filter(key="graph").exists())
        self.assertTrue(Application.objects.filter(user=user).exists())

    def test_slack_at_once_cache_invalidations_are_one_round_trip(self) -> None:
        """The member-home and learner-state invalidations: one write on Redis.

        Production's backend writes them in one ``set_many_pickled`` (a Lua
        ``EVAL``); with the rate-limit admission that is the request's two
        Redis round trips (it logged six before 34e637cd).
        """

        import pickle

        from django.core.cache import caches

        self._slack_join("slack-cache-warm")
        backend = caches["default"]
        batches: list[list[str]] = []

        def set_many_pickled(items: dict[str, tuple[bytes, int]]) -> None:
            batches.append(sorted(items))
            for key, (blob, ttl) in items.items():
                backend.set(key, pickle.loads(blob), ttl)

        with patch.object(backend, "set_many_pickled", set_many_pickled, create=True):
            _, _, user = self._slack_join("slack-cache")
        calls = self.cache_calls
        self.assertEqual(len(batches), 1, batches)
        self.assertTrue(any(f"member-home:v1:{user.pk}" in key for key in batches[0]), batches)
        self.assertTrue(any(f"learner-state:user:{user.pk}" in key for key in batches[0]), batches)
        # Nothing else touched the cache: the fake's own replay of the batch
        # (one ``set`` per key) is all the counter saw.
        self.assertEqual(calls.calls, ["default.set"] * len(batches[0]), calls)

    def test_batched_graph_lock_sees_what_committed_while_it_waited(self) -> None:
        """The batch is separate statements: the writes run on a snapshot taken after the lock.

        A concurrent graph decision holding the lock commits a row while this
        batch waits; the statement after the lock sees it.  (One CTE holding
        ``FOR UPDATE`` would not: it keeps the snapshot from before its wait.)
        """

        import threading
        import time

        import psycopg

        from onboarding import pg_writes

        MonitorState.objects.get_or_create(key="graph")
        holder = psycopg.connect(**connection.get_connection_params())
        seen: list[Any] = []
        failures: list[BaseException] = []

        def batched() -> None:
            try:
                with transaction.atomic():
                    lock = pg_writes._graph_lock_batch("default")
                    assert lock is not None
                    with connection.cursor() as cursor:
                        seen.append(
                            pg_writes._fetch_under_graph_lock(
                                cursor,
                                lock,
                                'SELECT COUNT(*) FROM "slack_access_monitorstate" WHERE "key" = %s',
                                ["committed-while-waiting"],
                            )
                        )
            except BaseException as error:  # pragma: no cover - reported below
                failures.append(error)
            finally:
                connection.close()

        try:
            holder.execute(
                'SELECT "key" FROM "slack_access_monitorstate" WHERE "key" = %s FOR UPDATE',
                ["graph"],
            )
            holder.execute(
                'INSERT INTO "slack_access_monitorstate" ("key") VALUES (%s)',
                ["committed-while-waiting"],
            )
            worker = threading.Thread(target=batched)
            worker.start()
            deadline = time.monotonic() + 10
            waiting = False
            while not waiting and time.monotonic() < deadline:
                with psycopg.connect(**connection.get_connection_params()) as probe:
                    row = probe.execute(
                        "SELECT EXISTS(SELECT 1 FROM pg_stat_activity"
                        " WHERE wait_event_type = 'Lock' AND query LIKE %s)",
                        ['%"slack_access_monitorstate"%FOR UPDATE;%'],
                    ).fetchone()
                    waiting = bool(row and row[0])
                time.sleep(0.05)
            self.assertTrue(waiting, "the batch never waited for the graph lock")
            holder.commit()
            worker.join(10)
        finally:
            holder.close()
        self.assertFalse(failures, failures)
        self.assertEqual(seen, [(1,)])

    @override_settings(SLACK_WORKSPACE_ID="TSPEEDJOIN")
    def test_slack_join_read_budget(self) -> None:
        user = self.member(_address("slack-get"))
        client = Client()
        client.force_login(user)
        client.get(SLACK_LINKEDIN)  # Warm page chrome and template loading.
        with routed_statements() as routed:
            response = client.get(SLACK_LINKEDIN)
        self.assertContains(response, "Get my verification code")
        # The session, user and join state come from the standby.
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
            response, _ = self.routed(client, SLACK_LINKEDIN, dict(SLACK_RULES))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(PendingIntent.objects.filter(user=user).exists())
        self.assertFalse(LearnerProfile.objects.filter(user=user).exists())
        self.assertEqual(Decision.objects.filter(application=application).count(), 1)

    @override_settings(SLACK_WORKSPACE_ID="TSPEEDJOIN")
    def test_slack_standby_precheck_cannot_override_new_primary_standing(self) -> None:
        warm = services._warm_confirm_reads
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

                def change_after_precheck(intent, inactive=mode == "inactive", user_id=user.pk):
                    # After the (stale) precheck, before the locked write batch.
                    if inactive:
                        User.objects.filter(pk=user_id).update(is_active=False)
                    warm(intent)

                with (
                    patch.object(
                        services, "member_state", return_value=services.MemberState(True, False)
                    ),
                    patch("slack_access.rate_limits._admit_redis", return_value=True),
                    patch.object(
                        services, "_warm_confirm_reads", side_effect=change_after_precheck
                    ),
                ):
                    response, _ = self.routed(client, SLACK_LINKEDIN, dict(SLACK_RULES))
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
        self.assertLessEqual(len(primary), 3, routed.describe())
        self.assertEqual(
            sum("confirmed_ev AS" in sql and "reg_row AS" in sql for sql in primary),
            1,
            routed.describe(),
        )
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

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_member_confirmation_defers_redis_and_leaves_session_untouched(self) -> None:
        from django.core.cache import caches

        from core.home_auth_cache import user_auth_gen_key
        from courses.views.registration_panel import FLASH_CONFIRMED, FLASH_COOKIE

        email = _address("deferred-confirm")
        client = Client()
        user = self.member(email, verified=False)
        client.force_login(user)
        self.course_submit(client, email, member=True)
        backend = caches["default"]
        path = _confirm_path(email)
        client.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)
        with (
            patch("core.cache_backends.FailOpenRedisCache", type(backend)),
            patch.object(backend, "set_many_pickled", create=True) as write,
            patch("onboarding.services._submit_cache_flush") as submit,
            count_cache_calls() as calls,
        ):
            response, routed = self.routed(client, path, {})
            self.assertEqual(response.status_code, 302)
            self.assertEqual(calls.total, 0, repr(calls))
            write.assert_not_called()
            submit.assert_called_once()
            submit.call_args.args[0]()
            write.assert_called_once()
            items = write.call_args.args[0]
            self.assertIn(user_auth_gen_key(user.pk), items)
            self.assertIn(f"learner-state:user:{user.pk}", items)
        sql = _steady([q for _, q in routed.statements])
        self.assertLessEqual(len(sql), 4, routed.describe())
        self.assertEqual(
            sum("courses_learnerprofile" in q for q in sql if q.strip().startswith("SELECT")), 1
        )
        self.assertFalse(any('UPDATE "django_session"' in q for q in sql))
        self.assertIn(FLASH_COOKIE, response.cookies)
        page = client.get(self.page)
        self.assertEqual(page.context["registration_flash"], FLASH_CONFIRMED)
        self.assertEqual(page.cookies[FLASH_COOKIE].value, "")
        self.assertEqual(client.get(self.page).context["registration_flash"], "")

    def test_member_changed_after_standby_read_cannot_complete(self) -> None:
        email = _address("member-changed-before-lock")
        user = self.member(email, verified=False)
        client = Client()
        client.force_login(user)
        self.course_submit(client, email, member=True)
        lookup = services.pg_writes.pg_token_lookup

        def changed(*args, **kwargs):
            result = lookup(*args, **kwargs)
            User.objects.using("default").filter(pk=user.pk).update(email=_address("other"))
            return result

        with patch("onboarding.pg_writes.pg_token_lookup", side_effect=changed):
            response, _ = self.click(client, email)
        self.assertEqual(response.status_code, 409)
        self.assertFalse(CourseRegistration.objects.filter(user=user).exists())
        self.assertFalse(LearnerProfile.objects.filter(user=user).exists())
        self.assertFalse(EmailAddress.objects.get(user=user).verified)
        self.assertFalse(User.objects.get(pk=user.pk).newsletter_subscribed)
        self.assertIsNone(PendingIntent.objects.get(user=user).completed_at)

    def test_member_stale_profile_uses_current_registration_fields(self) -> None:
        email = _address("member-changed-profile")
        user = self.member(email, verified=False)
        client = Client()
        client.force_login(user)
        self.course_submit(client, email, member=True)
        lookup = services.pg_writes.pg_token_lookup

        def changed(*args, **kwargs):
            result = lookup(*args, **kwargs)
            LearnerProfile.objects.using("default").create(user=user, years_experience="5")
            return result

        with patch("onboarding.pg_writes.pg_token_lookup", side_effect=changed):
            response, _ = self.click(client, email)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(CourseRegistration.objects.get(user=user).years_experience, "5")
        self.assertEqual(LearnerProfile.objects.filter(user=user).count(), 1)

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

    def test_confirm_checks_existing_certificate_delivery_in_the_survey_query(self) -> None:
        from course_management.package_mail import mail_idempotency_key
        from surveys.models import Survey, SurveyResponse, SurveyVersion
        from surveys.respondents import PURPOSE_TREE

        CohortSignupEvents.objects.create(cohort=self.cohort)
        email = _address("existing-certificate")
        user = self.member(email, verified=False)
        survey = Survey.objects.create(
            slug="issued-onboarding-certificate", account_after_submit=True
        )
        version = SurveyVersion.objects.create(survey=survey, number=1, definition={})
        survey_response = SurveyResponse.objects.create(
            version=version,
            user=user,
            submission_token=uuid.uuid4(),
            certificate_requested=True,
            certificate_name="Synthetic Member",
            certificate_name_confirmed_at=timezone.now(),
        )
        key = mail_idempotency_key(PURPOSE_TREE, str(survey_response.pk))
        EmailDelivery.objects.create(
            idempotency_key=key,
            purpose=PURPOSE_TREE,
            template_key=PURPOSE_TREE,
            recipient_email=email,
            recipient_user=user,
            state=EmailDelivery.State.PENDING,
        )
        client = Client()
        self.course_submit(client, email, member=False)

        response, routed = self.click(client, email)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.wsgi_request.META[OUTCOME_ENVIRON_KEY], "confirmed")
        survey_queries = [
            sql
            for sql in routed.primary
            if sql.lstrip().startswith("SELECT") and 'FROM "surveys_surveyresponse"' in sql
        ]
        self.assertEqual(len(survey_queries), 1, routed.describe())
        self.assertIn('FROM "cb_mail_emaildelivery"', survey_queries[0])
        self.assertFalse(
            [
                sql
                for sql in routed.primary
                if sql.lstrip().startswith("SELECT")
                and 'FROM "cb_mail_emaildelivery"' in sql
                and sql not in survey_queries
            ],
            routed.describe(),
        )
        self.assert_course_confirmed(email)
        self.assertNotIn("_auth_user_id", client.session)
        self.assertEqual(EmailDelivery.objects.filter(idempotency_key=key).count(), 1)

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
        # Warm runtime_config outside override_settings to measure steady-state prod dbp.
        with (
            override_settings(COMMUNITY_BASE=_relay_settings()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
            patch("core.db_router._postgres", return_value=connection.vendor == "postgresql"),
        ):
            warm_email = _address("visitor-confirm-warm-seed")
            warm_client = Client()
            warm_client.post(self.action, self.course_form(warm_email))
            warm_client.post("/onboarding/course/", {"email": warm_email, **ANSWERS})
            warm_client.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)
            warm_client.post(_confirm_path(warm_email), {})
            confirm_url = _confirm_path(email)
            # A link opened from the mail app can have a fresh browser session.
            with routed_statements() as routed, count_cache_calls() as calls:
                response = Client().post(confirm_url, {})
        self.assertEqual(response.status_code, 302)
        primary = _real(routed.primary)
        self.assertLessEqual(len(primary), CONFIRM_COURSE_VISITOR_BUDGET, routed.describe())
        self.assertEqual(calls.total, 0, repr(calls))
        self.assert_course_confirmed(email)

    def test_course_visitor_confirm_in_the_submitting_browser(self) -> None:
        CohortSignupEvents.objects.create(cohort=self.cohort)
        email = _address("visitor-same-browser")
        client = Client()
        with (
            override_settings(COMMUNITY_BASE=_relay_settings()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
            patch("core.db_router._postgres", return_value=connection.vendor == "postgresql"),
        ):
            client.post(self.action, self.course_form(email))
            client.post("/onboarding/course/", {"email": email, **ANSWERS})
            client.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)
            # Warm runtime_config stamp once within override_settings.
            from course_management.observability.events import event_schema_version

            event_schema_version()
            confirm_url = _confirm_path(email)
            with routed_statements() as routed, count_cache_calls() as calls:
                response = client.post(confirm_url, {})
        self.assertEqual(response.status_code, 302)
        primary = _real(routed.primary)
        self.assertLessEqual(len(primary), CONFIRM_COURSE_VISITOR_BUDGET, routed.describe())
        self.assertEqual(calls.total, 0, repr(calls))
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
        self.routed(client, SLACK_LINKEDIN, dict(SLACK_RULES))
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
            services.start_intent(action="slack", email=email, answers=dict(ANSWERS))
        response, routed = self.click(client, email)
        self.assertEqual(response.status_code, 302)
        primary = _real(routed.primary)
        self.assertLessEqual(len(primary), CONFIRM_SLACK_BUDGET, routed.describe())
        intent = PendingIntent.objects.get(email_normalized=email)
        self.assertIsNotNone(intent.completed_at)
        self.assertEqual(Application.objects.filter(user__email=email).count(), 1)
        self.assertTrue(EmailAddress.objects.filter(user=intent.user, verified=True).exists())
        self.assertEqual(LearnerProfile.objects.get(user=intent.user).about_me, ANSWERS["about_me"])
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

    def test_null_cohort_next_edition_campaign_start_and_confirm_budgets(self) -> None:
        """Campaigns with ``current_course=None`` resolve ``hosting_family`` in 1 SQL, 0 cache."""

        from core.ttl_cache import clear_all_ttl_caches

        next_family = Course.objects.create(slug="llm-next-ed", title="LLM Next Edition")
        Cohort.objects.create(
            course=next_family,
            slug="llm-next-ed-2026",
            title="LLM Next Edition 2026",
            description="past cohort",
            year=2026,
            visible=True,
            registration_url="https://datatalks.club/register/llm-next-ed/",
        )
        next_campaign = RegistrationCampaign.objects.create(
            slug="llm-next-ed",
            title="LLM Next Edition",
            current_course=None,
            is_active=True,
        )
        next_page = reverse("course_family", args=[next_family.slug])
        next_action = reverse("registration_campaign", args=[next_campaign.slug])

        with (
            override_settings(COMMUNITY_BASE=_relay_settings()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
            patch("core.db_router._postgres", return_value=connection.vendor == "postgresql"),
        ):
            # Prime runtime_config stamp once under steady-state settings.
            from course_management.mail_preferences import get_bool_setting
            from course_management.observability.events import event_schema_version

            event_schema_version()
            get_bool_setting("relay.transactional_dry_run")
            email = _address("null-cohort-visitor")
            client = Client()
            client.post(
                next_action,
                {
                    "page": next_page,
                    "email": email,
                    "name": "Next Learner",
                    "country": "Germany",
                    "role": CourseRegistration.Role.DATA_ENGINEER,
                    "accepted_newsletter": "on",
                },
            )
            client.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)
            clear_all_ttl_caches()
            with routed_statements() as start_routed, count_cache_calls() as start_calls:
                start_resp = client.post("/onboarding/course/", {"email": email, **ANSWERS})
            self.assertEqual(start_resp.status_code, 302)
            self.assertLessEqual(
                len(_real(start_routed.primary)),
                SUBMIT_MAILS_LINK_BUDGET,
                start_routed.describe(),
            )
            self.assertLessEqual(
                len(_steady(start_routed.primary)),
                SUBMIT_MAILS_LINK_WARM_BUDGET,
                start_routed.describe(),
            )
            self.assertLessEqual(
                len(_steady([sql for _, sql in start_routed.statements])),
                4,
                start_routed.describe(),
            )
            self.assertEqual(start_calls.total, 0, repr(start_calls))

            confirm_url = _confirm_path(email)
            clear_all_ttl_caches()
            event_schema_version()
            fresh_browser = Client()
            with routed_statements() as conf_routed, count_cache_calls() as conf_calls:
                conf_resp = fresh_browser.post(confirm_url, {})
            self.assertEqual(conf_resp.status_code, 302)
            self.assertEqual(conf_resp["Location"], f"{next_page}#register")
            self.assertLessEqual(
                len(_real(conf_routed.primary)),
                CONFIRM_COURSE_VISITOR_BUDGET,
                conf_routed.describe(),
            )
            self.assertLessEqual(
                len(_real([sql for _, sql in conf_routed.statements])),
                4,
                conf_routed.describe(),
            )
            self.assertEqual(conf_calls.total, 0, repr(conf_calls))

    def test_enrolled_member_confirm_batches_cache_and_skips_enrollment_rescan(self) -> None:
        """Enrolled member updating bio skips ``display_public_profile`` scan and batches cache."""

        import pickle

        from courses.models import Enrollment

        email = _address("enrolled-member-confirm")
        user = self.member(email, verified=False)
        Enrollment.objects.create(student=user, course=self.cohort, display_public_profile=True)
        LearnerProfile.objects.create(
            user=user, about_me="Initial bio", certificate_name="New Person"
        )
        client = Client()
        client.force_login(user)

        recorded_pickled: list[dict[str, tuple[bytes, int]]] = []

        def fake_set_many_pickled(entries: dict[str, tuple[bytes, int]]) -> bool:
            recorded_pickled.append(dict(entries))
            return True

        with (
            override_settings(COMMUNITY_BASE=_relay_settings()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
            patch("core.db_router._postgres", return_value=connection.vendor == "postgresql"),
        ):
            from course_management.mail_preferences import get_bool_setting
            from course_management.observability.events import event_schema_version

            event_schema_version()
            get_bool_setting("relay.transactional_dry_run")
            client.post(self.action, self.course_form(email))
            client.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)
            with routed_statements() as start_routed, count_cache_calls() as start_calls:
                start_resp = client.post("/onboarding/course/", dict(ANSWERS))
            self.assertEqual(start_resp.status_code, 302)
            self.assertLessEqual(
                len(_real(start_routed.primary)),
                SUBMIT_MAILS_LINK_BUDGET,
                start_routed.describe(),
            )
            self.assertLessEqual(
                len(_steady(start_routed.primary)),
                SUBMIT_MAILS_LINK_WARM_BUDGET,
                start_routed.describe(),
            )
            self.assertLessEqual(
                len(_steady([sql for _, sql in start_routed.statements])),
                5,
                start_routed.describe(),
            )
            self.assertEqual(start_calls.total, 0, repr(start_calls))

            client.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)
            from django.core.cache import caches

            default_cache = caches["default"]
            confirm_url = _confirm_path(email)
            with (
                patch.object(
                    default_cache,
                    "set_many_pickled",
                    side_effect=fake_set_many_pickled,
                    create=True,
                ),
                routed_statements() as conf_routed,
                count_cache_calls() as conf_calls,
            ):
                conf_resp = client.post(confirm_url, {})
            self.assertEqual(conf_resp.status_code, 302)
            self.assertLessEqual(
                len(_real(conf_routed.primary)),
                CONFIRM_COURSE_BUDGET,
                conf_routed.describe(),
            )
            self.assertFalse(
                [sql for sql in conf_routed.primary if "display_public_profile" in sql],
                conf_routed.describe(),
            )
            # Zero regular cache calls when FailOpenRedisCache.set_many_pickled handles the batch!
            self.assertEqual(conf_calls.total, 0, repr(conf_calls))
            self.assertEqual(len(recorded_pickled), 1)
            batch_map = recorded_pickled[0]
            home_key = f"member-home:v1:{user.pk}"
            self.assertIn(home_key, batch_map)
            self.assertIsNone(pickle.loads(batch_map[home_key][0]))
            self.assertEqual(batch_map[home_key][1], 1)
            self.assertIn(f"learner-state:user:{user.pk}", batch_map)
            self.assertIn(f"leaderboard_profile_version:{user.pk}", batch_map)

    def test_event_series_and_newsletter_start_and_confirm_budgets(self) -> None:
        """``event``, multi-session ``series``, and ``newsletter`` meet PG16 SQL/cache budgets."""

        from community_base.events.models import (
            Event,
            EventRegistration,
            EventSeries,
            SeriesRegistration,
        )

        from core.models import PendingNewsletterSignup
        from events.identity import create_event_identity
        from events.registration import attach_series_session
        from onboarding import entry
        from test_support.event_pictures import TEST_EVENT_PICTURE

        def seed_carry(client: Client, action: str, ctx: dict[str, str], email: str = "") -> None:
            session = client.session
            carry = dict(session.get(entry.SESSION_CARRY) or {})
            carry[action] = {
                "context": dict(ctx),
                "answers": {},
                "email": email,
                "newsletter": True,
            }
            session[entry.SESSION_CARRY] = carry
            session.save()

        series = EventSeries.objects.create(
            name="Speed Weekly Talks",
            slug="speed-weekly-talks",
            is_active=True,
            visibility="public",
        )
        solo_event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            title="Solo Speed Event",
            event_type="webinar",
            speakers=[("janedoe", "Jane Doe")],
            description="Detailed description for solo speed talk.",
            starts_at=(timezone.now() + timedelta(days=7)).replace(microsecond=0),
        )
        events_created: list[Event] = []
        for idx in range(1, 4):
            occ = create_event_identity(
                picture=TEST_EVENT_PICTURE,
                title=f"Speed Talk {idx}",
                event_type="webinar",
                speakers=[("janedoe", "Jane Doe")],
                description=f"Detailed description for speed talk {idx}.",
                starts_at=(timezone.now() + timedelta(days=10 + idx)).replace(microsecond=0),
            )
            attach_series_session(occ, series, position=idx)
            events_created.append(occ)

        with (
            override_settings(
                COMMUNITY_BASE={**_relay_settings(), "RELAY_BASE_URL": "https://relay.invalid"}
            ),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
            patch("core.db_router._postgres", return_value=connection.vendor == "postgresql"),
        ):
            from course_management.mail_preferences import get_bool_setting
            from course_management.observability.events import event_schema_version

            event_schema_version()
            get_bool_setting("relay.transactional_dry_run")

            # 1. Event visitor start + confirm
            c_ev = Client()
            em_ev = _address("event-visitor")
            seed_carry(c_ev, "event", {"event": str(solo_event.pk)}, em_ev)
            c_ev.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)
            with routed_statements() as r_ev_s, count_cache_calls() as ca_ev_s:
                resp_ev_s = c_ev.post(
                    "/onboarding/event/",
                    {"email": em_ev, "about_me": "Event bio", "newsletter": "on"},
                )
            self.assertEqual(resp_ev_s.status_code, 302)
            self.assertLessEqual(len(_steady(r_ev_s.primary)), 2, r_ev_s.describe())
            self.assertLessEqual(
                len(_steady([s for _, s in r_ev_s.statements])), 4, r_ev_s.describe()
            )
            self.assertEqual(ca_ev_s.total, 0, repr(ca_ev_s))

            ev_confirm_url = _confirm_path(em_ev)
            with routed_statements() as r_ev_c, count_cache_calls() as ca_ev_c:
                resp_ev_c = Client().post(ev_confirm_url, {})
            self.assertEqual(resp_ev_c.status_code, 302)
            self.assertLessEqual(len(_steady(r_ev_c.primary)), 4, r_ev_c.describe())
            self.assertLessEqual(ca_ev_c.total, 1, repr(ca_ev_c))
            from event_registrants.registrant_mail import CONFIRMED_HANDLER

            seat = EventRegistration.objects.get(
                event=solo_event,
                normalized_email=em_ev,
                status=EventRegistration.Status.CONFIRMED,
            )
            self.assertTrue(
                JobIntent.objects.filter(
                    handler=CONFIRMED_HANDLER,
                    payload__registration_id=str(seat.pk),
                ).exists()
            )

            # 2. Multi-session series visitor start + confirm + member confirm
            c_ser = Client()
            em_ser = _address("series-visitor")
            seed_carry(c_ser, "series", {"series": str(series.pk)}, em_ser)
            c_ser.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)
            with routed_statements() as r_ser_s, count_cache_calls() as ca_ser_s:
                resp_ser_s = c_ser.post(
                    "/onboarding/series/",
                    {"email": em_ser, "about_me": "Series bio", "newsletter": "on"},
                )
            self.assertEqual(resp_ser_s.status_code, 302)
            self.assertLessEqual(len(_steady(r_ser_s.primary)), 2, r_ser_s.describe())
            self.assertLessEqual(
                len(_steady([s for _, s in r_ser_s.statements])), 4, r_ser_s.describe()
            )
            self.assertEqual(ca_ser_s.total, 0, repr(ca_ser_s))

            ser_confirm_url = _confirm_path(em_ser)
            with routed_statements() as r_ser_c, count_cache_calls() as ca_ser_c:
                resp_ser_c = Client().post(ser_confirm_url, {})
            self.assertEqual(resp_ser_c.status_code, 302)
            self.assertLessEqual(len(_steady(r_ser_c.primary)), 4, r_ser_c.describe())
            self.assertLessEqual(ca_ser_c.total, 2, repr(ca_ser_c))
            self.assertTrue(
                SeriesRegistration.objects.filter(series=series, user__email=em_ser).exists()
            )
            self.assertEqual(
                EventRegistration.objects.filter(
                    event__in=events_created,
                    normalized_email=em_ser,
                    status=EventRegistration.Status.CONFIRMED,
                ).count(),
                3,
            )
            from events.series_mail import SERIES_REGISTERED

            self.assertTrue(
                EmailDelivery.objects.filter(
                    purpose=SERIES_REGISTERED, recipient_email=em_ser
                ).exists()
            )

            # Series member confirm (<= 3 primary statements!)
            em_ser_m = _address("series-member")
            u_ser_m = self.member(em_ser_m, verified=False)
            c_ser_m = Client()
            c_ser_m.force_login(u_ser_m)
            seed_carry(c_ser_m, "series", {"series": str(series.pk)}, em_ser_m)
            c_ser_m.post("/onboarding/series/", {"about_me": "Member series bio"})
            c_ser_m.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)
            ser_m_confirm_url = _confirm_path(em_ser_m)
            with routed_statements() as r_ser_mc, count_cache_calls() as ca_ser_mc:
                resp_ser_mc = c_ser_m.post(ser_m_confirm_url, {})
            self.assertEqual(resp_ser_mc.status_code, 302)
            self.assertLessEqual(len(_steady(r_ser_mc.primary)), 3, r_ser_mc.describe())
            self.assertLessEqual(ca_ser_mc.total, 2, repr(ca_ser_mc))

            # 3. Newsletter visitor start + confirm
            c_nl = Client()
            em_nl = _address("newsletter-visitor")
            seed_carry(c_nl, "newsletter", {}, em_nl)
            c_nl.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)
            with routed_statements() as r_nl_s, count_cache_calls() as ca_nl_s:
                resp_nl_s = c_nl.post(
                    "/onboarding/newsletter/",
                    {"email": em_nl, "about_me": "Newsletter bio"},
                )
            self.assertEqual(resp_nl_s.status_code, 302)
            self.assertLessEqual(len(_steady(r_nl_s.primary)), 2, r_nl_s.describe())
            self.assertLessEqual(
                len(_steady([s for _, s in r_nl_s.statements])), 4, r_nl_s.describe()
            )
            self.assertEqual(ca_nl_s.total, 0, repr(ca_nl_s))

            nl_confirm_url = _confirm_path(em_nl)
            with routed_statements() as r_nl_c, count_cache_calls() as ca_nl_c:
                resp_nl_c = Client().post(nl_confirm_url, {})
            self.assertEqual(resp_nl_c.status_code, 302)
            self.assertLessEqual(len(_steady(r_nl_c.primary)), 4, r_nl_c.describe())
            self.assertEqual(ca_nl_c.total, 0, repr(ca_nl_c))
            self.assertTrue(
                PendingNewsletterSignup.objects.filter(
                    normalized_email=em_nl, queued_at__isnull=False
                ).exists()
            )
            self.assertTrue(JobIntent.objects.filter(handler="core.newsletter.subscribe").exists())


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

    def test_two_parallel_member_confirms_issue_one_registration_and_one_consent(self) -> None:
        email = _address("parallel-member")
        member = self.member(email, verified=False)
        client = Client()
        client.force_login(member)
        self.course_submit(client, email, member=True)
        path = _confirm_path(email)
        both_read = Barrier(2)
        lookup = services.pg_writes.pg_token_lookup

        def synchronized_lookup(*args, **kwargs):
            result = lookup(*args, **kwargs)
            both_read.wait(timeout=10)
            return result

        def click() -> int:
            return Client().post(path).status_code

        with patch("onboarding.pg_writes.pg_token_lookup", side_effect=synchronized_lookup):
            statuses = _run_together([click, click])
        self.assertEqual(statuses, [302, 302], statuses)
        registration = CourseRegistration.objects.get(user=member)
        self.assertEqual(
            JobIntent.objects.filter(
                handler=REGISTRATION_CREATED_HANDLER,
                payload__registration_id=registration.pk,
            ).count(),
            1,
        )
        self.assertEqual(
            JobIntent.objects.filter(
                handler=CHECKED_CONSENT_HANDLER, payload__user_id=member.pk
            ).count(),
            1,
        )

    def test_distinct_tokens_waiting_on_same_member_create_one_registration(self) -> None:
        import time

        email = _address("parallel-links")
        member = self.member(email, verified=False)
        client = Client()
        client.force_login(member)
        self.course_submit(client, email, member=True)
        first = _confirm_path(email)
        second = uuid.uuid4().hex
        intent = PendingIntent.objects.get(user=member)
        intent.pk = None
        intent.public_id = uuid.uuid4()
        intent.token_hash = services._token_hash(second)
        intent.save(force_insert=True)
        # Keep the member version stable to exercise a missing-row conflict.
        User.objects.filter(pk=member.pk).update(newsletter_subscribed=True)
        LearnerProfile.objects.filter(user=member).delete()

        def click() -> int:
            try:
                return Client().post(reverse("onboarding:confirm", args=[second])).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                User.objects.select_for_update().get(pk=member.pk)
                waiting = pool.submit(click)
                deadline = time.monotonic() + 10
                with connection.cursor() as cursor:
                    while True:
                        cursor.execute(
                            "SELECT EXISTS(SELECT 1 FROM pg_stat_activity "
                            "WHERE datname=current_database() AND pid<>pg_backend_pid() "
                            "AND wait_event_type='Lock' "
                            "AND query LIKE '%locked_member AS MATERIALIZED%')"
                        )
                        if cursor.fetchone()[0]:
                            break
                        self.assertFalse(waiting.done(), "second click did not block")
                        self.assertLess(time.monotonic(), deadline)
                        cursor.execute("SELECT pg_stat_clear_snapshot()")
                        time.sleep(0.02)
                self.assertEqual(Client().post(first).status_code, 302)
            self.assertEqual(waiting.result(timeout=10), 302)
        self.assertEqual(
            PendingIntent.objects.filter(user=member, completed_at__isnull=False).count(), 2
        )
        self.assertEqual(LearnerProfile.objects.filter(user=member).count(), 1)
        registration = CourseRegistration.objects.get(user=member)
        self.assertEqual(
            JobIntent.objects.filter(
                handler=REGISTRATION_CREATED_HANDLER, payload__registration_id=registration.pk
            ).count(),
            1,
        )
