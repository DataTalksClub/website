"""Registration POST on the primary: 20 statements down to 6 (intake 921b7eb3).

Production (9 Dec 2026, VictoriaLogs ``registration_phases``) logged 20
statements, all on the primary, for a signed-in member registering for a
course.  Captured before the change in this module's harness (autocommit as
production, the read-replica router recording where each statement goes):
session, user and registrations read on the primary; the address claim as
INSERT-or-nothing plus a locked read; the registration INSERT; the profile
as SELECT, savepoint, INSERT of the defaults, release and UPDATE; the job
intent as savepoint, SELECT, savepoint, INSERT and two releases; the session
UPDATE -- 18, plus ``pg_current_wal_lsn()`` in production.

Now: the three reads go to the standby until the first write
(``DB_REPLICA_UNTIL_WRITE_URL_NAMES``), the claim is one upsert, the profile
is one UPDATE, the intent is one insert-or-nothing.

A member on this path always has a profile row: the one-click path needs the
questionnaire's bio, which lives on that row (91a111ba), and
``answered_member`` creates it.  The budget test renames nobody; a rename is
the leaderboard's own reads (``courses.leaderboard``), pinned by the test after
it.
"""

from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from allauth.account.models import EmailAddress
from community_base.jobs.models import JobIntent
from django.conf import settings
from django.core.cache import cache
from django.db import close_old_connections, connection, connections, transaction
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from accounts.tests.test_signin_phases import routed_statements
from core.ttl_cache import clear_all_ttl_caches
from course_management.observability.events import event_schema_version
from courses.email_validation import clear_mx_cache
from courses.models import (
    Cohort,
    Course,
    CourseRegistration,
    Enrollment,
    LearnerProfile,
    RegistrationCampaign,
)
from courses.models.email_verification import EmailVerification
from courses.services import email_verification, registration_flow, self_paced
from courses.services.learner_state import _user_stamp_key
from courses.services.member_home_cache import member_home_key
from courses.services.registration_flow import (
    REGISTRATION_CREATED_HANDLER,
    insert_job_intent_once,
)
from courses.views.registration_form import next_cohort_defaults
from onboarding.tests.helpers import answered_member
from test_support.cache_calls import count_cache_calls

#: AC2 of intake 921b7eb3 is 8 primary statements in production, which adds
#: ``SELECT pg_current_wal_lsn()`` for the read-your-own-writes cookie; this
#: harness never runs it.  SQLite also shows the transaction's ``BEGIN`` as a
#: statement, which PostgreSQL's driver opens implicitly.
PRIMARY_BUDGET = 8 - 1


def _real(statements: list[str]) -> list[str]:
    return [sql for sql in statements if sql.strip().upper() != "BEGIN"]


def _relay_settings() -> dict[str, Any]:
    return {**settings.COMMUNITY_BASE, "JOBS_BACKEND": "relay", "RELAY_SUBMIT_ASYNC": True}


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class RegistrationPostPrimaryStatementTests(TransactionTestCase):
    def setUp(self) -> None:
        clear_mx_cache()
        self.addCleanup(clear_mx_cache)
        mx = patch(
            "courses.email_validation._mx_records_for_domain",
            return_value=[SimpleNamespace(exchange="mx.example.net.", preference=10)],
        )
        mx.start()
        self.addCleanup(mx.stop)
        family = Course.objects.create(slug="prim-zoomcamp", title="Prim Zoomcamp")
        cohort = Cohort.objects.create(
            course=family,
            slug="prim-zoomcamp-2027",
            title="Prim Zoomcamp 2027",
            description="x",
            year=2027,
            start_date=timezone.localdate() + timedelta(days=40),
        )
        campaign = RegistrationCampaign.objects.create(
            slug="prim-zoomcamp", title="Prim Zoomcamp", current_course=cohort, is_active=True
        )
        self.page = reverse("course_family", args=[family.slug])
        self.action = reverse("registration_campaign", args=[campaign.slug])

    def _member(self, email: str) -> User:
        account = User.objects.create_user(
            username=email, email=email, password="pw", newsletter_subscribed=True
        )
        EmailAddress.objects.create(user=account, email=email, verified=True, primary=True)
        LearnerProfile.objects.create(
            user=account,
            certificate_name="Prim Member",
            country="Canada",
            region="North America",
            registration_role=CourseRegistration.Role.DATA_SCIENTIST,
            profile_confirmed_at=timezone.now() - timedelta(days=1),
        )
        return account

    def _bare_member(self, email: str):
        account = self._member(email=email)
        LearnerProfile.objects.filter(user=account).delete()
        return account

    def _named_member(self, email: str):
        """A one-click member whose profile row holds the questionnaire's bio and a name.

        Nothing else: the registration fills in the country and the role.
        """

        account = self._bare_member(email=email)
        answered_member(account)
        LearnerProfile.objects.filter(user=account).update(certificate_name="Bare Member")
        return account

    def _data(self) -> dict[str, str]:
        return {
            "page": self.page,
            "name": "Bare Member",
            "country": "Germany",
            "role": CourseRegistration.Role.DATA_ENGINEER,
        }

    def _post(self, client: Client, data: dict[str, str]):
        with (
            override_settings(COMMUNITY_BASE=_relay_settings()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
            # The harness has no standby connection to ask for positions
            # (production's one extra statement is in the budget's comment).
            patch("core.db_router.primary_wal_lsn", return_value=None),
            routed_statements() as routed,
        ):
            response = client.post(self.action, data)
        return response, routed

    def _warm(self) -> None:
        """A first POST fills the per-process campaign and settings caches."""

        cache.clear()
        clear_all_ttl_caches()
        client = Client()
        client.force_login(answered_member(self._member(email="warm-921b@example.com")))
        response, _routed = self._post(client, self._data())
        self.assertEqual(response.status_code, 302)
        event_schema_version()
        JobIntent.objects.all().delete()

    def test_member_registers_within_the_primary_budget(self) -> None:
        self._warm()
        account = self._named_member("bare-921b@example.com")
        client = Client()
        client.force_login(account)
        response, routed = self._post(client, self._data())
        self.assertEqual(response.status_code, 302)
        primary = _real(routed.primary)
        self.assertLessEqual(len(primary), PRIMARY_BUDGET, routed.describe())
        # The reads before the first write are the standby's; every write is
        # one statement: no savepoints, no locked read, no follow-up UPDATE.
        self.assertFalse([sql for sql in primary if sql.upper().startswith("SELECT")])
        self.assertFalse([sql for sql in primary if "SAVEPOINT" in sql.upper()])
        self.assertEqual(
            [sql.split('"')[1] for sql in primary if sql.startswith("INSERT")],
            ["courses_courseregistration", "cb_jobs_jobintent"],
            routed.describe(),
        )
        # The member's profile row is written in place, once.  The posted name
        # is the stored one, so the write renames nobody and the leaderboard
        # signal never reads for their public enrollments.
        self.assertEqual(
            [
                sql.split('"')[1]
                for sql in primary
                if sql.startswith("UPDATE") and "learnerprofile" in sql
            ],
            ["courses_learnerprofile"],
            routed.describe(),
        )
        registration = CourseRegistration.objects.get(user=account)
        self.assertTrue(registration.email_confirmed)
        self.assertFalse(registration.email_confirmation_token)
        profile = LearnerProfile.objects.get(user=account)
        self.assertEqual(profile.certificate_name, "Bare Member")
        self.assertEqual(profile.country, "Germany")
        self.assertEqual(profile.registration_role, CourseRegistration.Role.DATA_ENGINEER)
        # The "is this still correct?" stamp rides in the same UPDATE.
        self.assertIsNotNone(profile.profile_confirmed_at)
        intent = JobIntent.objects.get(
            handler=REGISTRATION_CREATED_HANDLER, payload__registration_id=registration.pk
        )
        self.assertEqual(intent.payload, {"registration_id": registration.pk, "kind": "registered"})
        self.assertFalse(EmailVerification.objects.filter(email_normalized=account.email).exists())

    def test_confirmed_member_registers_within_the_primary_budget(self) -> None:
        """AC for intake 28d500c6: the confirmed path costs no in-transaction reads.

        A verified address registers confirmed at once.  Its newsletter
        ``already_confirmed`` reuses the questionnaire check's joined read
        (no ``socialaccount_socialaccount`` round trip) and the seat check
        reuses the pre-transaction warm read (no primary SELECT): the
        primary sees the same writes as the unconfirmed path and no reads.
        """

        self._warm()
        account = self._named_member("confirmed-921b@example.com")
        EmailVerification.objects.create(
            email_normalized="confirmed-921b@example.com",
            confirmed_at=timezone.now(),
            confirmed_by=EmailVerification.Method.BACKFILL,
        )
        client = Client()
        client.force_login(account)
        response, routed = self._post(client, self._data())
        self.assertEqual(response.status_code, 302)
        primary = _real(routed.primary)
        self.assertLessEqual(len(primary), 3, routed.describe())
        self.assertFalse([sql for sql in primary if sql.upper().startswith("SELECT")])
        self.assertFalse([sql for sql in primary if "SAVEPOINT" in sql.upper()])
        self.assertFalse([sql for sql in primary if '"django_session"' in sql], routed.describe())
        self.assertEqual(
            [sql.split('"')[1] for sql in primary if sql.startswith("INSERT")],
            ["courses_courseregistration", "cb_jobs_jobintent"],
            routed.describe(),
        )
        self.assertEqual(
            [
                sql.split('"')[1]
                for sql in primary
                if sql.startswith("UPDATE") and "learnerprofile" in sql
            ],
            ["courses_learnerprofile"],
            routed.describe(),
        )
        registration = CourseRegistration.objects.get(user=account)
        self.assertTrue(registration.email_confirmed)
        intent = JobIntent.objects.get(
            handler=REGISTRATION_CREATED_HANDLER, payload__registration_id=registration.pk
        )
        self.assertEqual(intent.payload, {"registration_id": registration.pk, "kind": "registered"})

    def test_a_registration_that_renames_the_member_drops_their_public_pages(self) -> None:
        """The reads a rename costs are the leaderboard's own, and they stay in the budget.

        A member shown on a leaderboard under their account profile gets a
        ``certificate_name`` with this registration, so ``courses.leaderboard``
        reads their public enrollments and project submissions, then drops
        those pages' caches.
        """

        self._warm()
        account = self._bare_member("renamed-921b@example.com")
        cohort = Cohort.objects.get(slug="prim-zoomcamp-2027")
        enrollment = Enrollment.objects.create(
            student=account, course=cohort, display_public_profile=True
        )
        version_key = f"leaderboard_cache_version:{enrollment.course_id}"
        before = cache.get(version_key, 1)
        client = Client()
        client.force_login(answered_member(account))
        response, routed = self._post(client, self._data())
        self.assertEqual(response.status_code, 302)
        self.assertEqual(cache.get(version_key, 1), before + 1)
        primary = _real(routed.primary)
        self.assertLessEqual(len(primary), PRIMARY_BUDGET, routed.describe())
        lookups = [sql.split('"')[1] for sql in primary if sql.upper().startswith("SELECT")]
        self.assertEqual(
            lookups, ["courses_enrollment", "courses_projectsubmission"], routed.describe()
        )

    def test_duplicate_submit_returns_the_first_registration(self) -> None:
        self._warm()
        account = self._bare_member("dup-921b@example.com")
        client = Client()
        client.force_login(answered_member(account))
        first, _ = self._post(client, self._data())
        second, routed = self._post(client, self._data())
        self.assertEqual((first.status_code, second.status_code), (302, 302))
        self.assertEqual(second["Location"], first["Location"])
        self.assertEqual(CourseRegistration.objects.filter(user=account).count(), 1)
        registration = CourseRegistration.objects.get(user=account)
        self.assertEqual(
            JobIntent.objects.filter(
                handler=REGISTRATION_CREATED_HANDLER, payload__registration_id=registration.pk
            ).count(),
            1,
        )
        self.assertFalse([sql for sql in routed.primary if sql.startswith("INSERT")])

    def test_duplicate_that_slips_past_a_lagging_read_is_still_one_row(self) -> None:
        """The standby missed the first row: the unique pair answers instead."""

        self._warm()
        account = self._bare_member("lag-921b@example.com")
        client = Client()
        client.force_login(answered_member(account))
        first, _ = self._post(client, self._data())
        with patch("courses.services.registration_flow.existing_registration") as lagging:
            existing = CourseRegistration.objects.get(user=account)
            lagging.side_effect = [None, existing]
            second, _ = self._post(client, self._data())
        self.assertEqual((first.status_code, second.status_code), (302, 302))
        self.assertEqual(CourseRegistration.objects.filter(user=account).count(), 1)
        registration = CourseRegistration.objects.get(user=account)
        self.assertEqual(
            JobIntent.objects.filter(
                handler=REGISTRATION_CREATED_HANDLER, payload__registration_id=registration.pk
            ).count(),
            1,
        )

    def test_profile_written_meanwhile_gets_the_registration_values(self) -> None:
        """The joined read saw no row, another tab created one: no unique failure."""

        self._warm()
        account = self._bare_member("tab-921b@example.com")
        client = Client()
        client.force_login(answered_member(account))
        real = LearnerProfile.objects.bulk_create

        def created_meanwhile(objs, **kwargs):
            LearnerProfile.objects.create(user=account, certificate_name="Old Name")
            return real(objs, **kwargs)

        with patch.object(LearnerProfile.objects, "bulk_create", side_effect=created_meanwhile):
            response, _ = self._post(client, self._data())
        self.assertEqual(response.status_code, 302)
        profile = LearnerProfile.objects.get(user=account)
        self.assertEqual(profile.certificate_name, "Bare Member")
        self.assertEqual(profile.country, "Germany")
        self.assertIsNotNone(profile.profile_confirmed_at)


class JobIntentInsertTests(TransactionTestCase):
    def setUp(self) -> None:
        relay = patch("community_base.jobs.backends.relay.submit_async", return_value=True)
        relay.start()
        self.addCleanup(relay.stop)
        backend = override_settings(COMMUNITY_BASE=_relay_settings())
        backend.enable()
        self.addCleanup(backend.disable)

    def test_one_statement_and_a_repeated_key_keeps_the_first_intent(self) -> None:
        from django.test.utils import CaptureQueriesContext

        payload = {"registration_id": 1, "kind": "confirmation"}
        with transaction.atomic():
            with CaptureQueriesContext(connection) as queries:
                created = insert_job_intent_once(
                    REGISTRATION_CREATED_HANDLER, "registration-created:1", payload, max_attempts=10
                )
            self.assertTrue(created)
            self.assertEqual(len(queries), 1, [q["sql"] for q in queries.captured_queries])
            again = insert_job_intent_once(
                REGISTRATION_CREATED_HANDLER, "registration-created:1", payload, max_attempts=10
            )
            self.assertFalse(again)
        intent = JobIntent.objects.get()
        self.assertEqual(intent.payload, payload)
        self.assertEqual(intent.max_attempts, 10)
        self.assertEqual(intent.status, JobIntent.Status.PENDING)

    def test_conflicting_key_and_bad_input_raise_as_the_stock_dispatch_does(self) -> None:
        from community_base.jobs.dispatch import DispatchConflict, DispatchError

        payload = {"registration_id": 2, "kind": "confirmation"}
        with self.assertRaises(DispatchError):
            insert_job_intent_once(
                REGISTRATION_CREATED_HANDLER, "registration-created:2", payload, max_attempts=10
            )
        with transaction.atomic():
            insert_job_intent_once(
                REGISTRATION_CREATED_HANDLER, "registration-created:2", payload, max_attempts=10
            )
            with self.assertRaises(DispatchConflict):
                insert_job_intent_once(
                    REGISTRATION_CREATED_HANDLER,
                    "registration-created:2",
                    {"registration_id": 3, "kind": "confirmation"},
                    max_attempts=10,
                )
            with self.assertRaises(DispatchError):
                insert_job_intent_once(
                    REGISTRATION_CREATED_HANDLER, "bad key!", payload, max_attempts=10
                )
            with self.assertRaises(DispatchError):
                insert_job_intent_once(
                    REGISTRATION_CREATED_HANDLER, "registration-created:9", payload, max_attempts=0
                )
        self.assertEqual(JobIntent.objects.count(), 1)

    def test_submit_runs_after_commit_only_for_a_new_intent(self) -> None:
        payload = {"registration_id": 4, "kind": "confirmation"}
        with patch("community_base.jobs.dispatch._best_effort_submit") as submit:
            with transaction.atomic():
                for _attempt in range(2):
                    insert_job_intent_once(
                        REGISTRATION_CREATED_HANDLER,
                        "registration-created:4",
                        payload,
                        max_attempts=10,
                    )
                submit.assert_not_called()
        submit.assert_called_once_with(JobIntent.objects.get().id)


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
class SimultaneousClaimTests(TransactionTestCase):
    """Two registrations for one address at the same instant: one email."""

    def test_only_one_simultaneous_claim_asks_for_the_email(self) -> None:
        from functools import partial

        now = timezone.now()

        def claim_and_hold(offset: int):
            # Each request has its own clock reading.
            moment = now + timedelta(microseconds=offset)
            with transaction.atomic():
                _row, decision = email_verification.claim("race-921b@example.com", moment)
                # Hold the lock a moment, as the registration INSERT does.
                connection.cursor().execute("SELECT pg_sleep(0.2)")
                return decision

        for previous in (None, "stale"):
            with self.subTest(previous=previous):
                EmailVerification.objects.all().delete()
                if previous == "stale":
                    EmailVerification.objects.create(
                        email_normalized="race-921b@example.com",
                        requested_at=now - email_verification.REQUEST_WINDOW * 2,
                    )
                decisions = _run_together([partial(claim_and_hold, i) for i in range(4)])
                self.assertEqual(
                    sorted(decisions, key=str),
                    sorted(
                        [email_verification.AWAITING] * 3 + [email_verification.REQUEST], key=str
                    ),
                    decisions,
                )
                self.assertEqual(EmailVerification.objects.count(), 1)


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class RegistrationGetPostCostTests(TransactionTestCase):
    """GET and POST ``/courses/register/<campaign>/``: SQL and Redis budgets (intake c875baa7).

    Measured before the change in this module's harness (autocommit as
    production, the read-replica router recording where each statement goes,
    ``test_support.cache_calls`` counting Redis round trips), warm caches:

    * a member's POST made 5 cache calls: the campaign cache read, then the
      registration row's signals dropped the member's Home cache and bumped
      their learner-state stamps twice each (now, and again on commit).  Now one
      ``delete_many`` and one ``set_many`` right after the commit: 3.
    * a campaign promoting no cohort (four of the six active campaigns in
      production) built its form's "next cohort" box from six family reads
      (``campaign_family`` twice, each a ``LIKE`` scan plus a same-slug read,
      then the newest edition and the open self-paced edition).  The shared
      campaign cache now carries the box's answer: its standalone GET went from
      11 standby statements to 4 (the campaign is no longer re-read either; the
      remaining reads are the base template's), its new-visitor POST from 7 to 1
      and its member POST from 10 standby statements to 4.
    """

    def setUp(self) -> None:
        cache.clear()
        clear_all_ttl_caches()
        self.addCleanup(clear_all_ttl_caches)
        clear_mx_cache()
        self.addCleanup(clear_mx_cache)
        mx = patch(
            "courses.email_validation._mx_records_for_domain",
            return_value=[SimpleNamespace(exchange="mx.example.net.", preference=10)],
        )
        mx.start()
        self.addCleanup(mx.stop)
        family = Course.objects.create(slug="cost-zoomcamp", title="Cost Zoomcamp")
        cohort = Cohort.objects.create(
            course=family,
            slug="cost-zoomcamp-2027",
            title="Cost Zoomcamp 2027",
            description="x",
            year=2027,
            start_date=timezone.localdate() + timedelta(days=40),
        )
        campaign = RegistrationCampaign.objects.create(
            slug="cost-zoomcamp", title="Cost Zoomcamp", current_course=cohort, is_active=True
        )
        self.page = reverse("course_family", args=[family.slug])
        self.action = reverse("registration_campaign", args=[campaign.slug])
        # A campaign promoting no cohort, with no family page of its own: the
        # standalone page and the "next cohort" box.  Its same-slug family has
        # an open self-paced edition.
        solo_family = Course.objects.create(slug="solo-cost", title="Solo Cost")
        self.self_paced = Cohort.objects.create(
            course=solo_family,
            slug="solo-cost-self-paced",
            title="Solo Cost self-paced",
            description="x",
            year=2026,
            delivery_mode="self_paced",
            visible=True,
        )
        self.solo = RegistrationCampaign.objects.create(
            slug="solo-cost", title="Solo Cost", is_active=True
        )
        self.solo_action = reverse("registration_campaign", args=[self.solo.slug])
        other_family = Course.objects.create(
            slug="other-cost-zoomcamp", title="Other Cost Zoomcamp"
        )
        self.other_cohort = Cohort.objects.create(
            course=other_family,
            slug="other-cost-zoomcamp-2026",
            title="Other Cost Zoomcamp 2026",
            description="x",
            year=2026,
            start_date=timezone.localdate() - timedelta(days=30),
        )
        self.other_campaign = RegistrationCampaign.objects.create(
            slug="other-cost-zoomcamp",
            title="Other Cost Zoomcamp",
            current_course=self.other_cohort,
            is_active=True,
        )

    def _member(self, email: str) -> User:
        account = User.objects.create_user(
            username=email, email=email, password="pw", newsletter_subscribed=True
        )
        EmailAddress.objects.create(user=account, email=email, verified=True, primary=True)
        LearnerProfile.objects.create(
            user=account,
            certificate_name="Cost Member",
            country="Canada",
            region="North America",
            registration_role=CourseRegistration.Role.DATA_SCIENTIST,
            profile_confirmed_at=timezone.now() - timedelta(days=1),
        )
        return answered_member(account)

    def _measure(self, call):
        with (
            override_settings(COMMUNITY_BASE=_relay_settings()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
            patch("core.db_router.primary_wal_lsn", return_value=None),
            count_cache_calls() as calls,
            routed_statements() as routed,
        ):
            response = call()
        return response, routed, calls

    @staticmethod
    def _standby(routed) -> list[str]:
        return [sql for alias, sql in routed.statements if alias == "standby"]

    @staticmethod
    def _family_scans(statements: list[str]) -> list[str]:
        return [sql for sql in statements if '."registration_url" LIKE' in sql]

    def test_member_post_sends_its_invalidations_once_after_commit(self) -> None:
        warm = Client()
        warm.force_login(self._member("warm-cost@example.com"))
        self._measure(lambda: warm.post(self.action, {"page": self.page}))
        account = self._member("member-cost@example.com")
        home_key = member_home_key(account.pk)
        cache.set(home_key, "stale home", 600)
        stamp_key = _user_stamp_key(account.pk)
        cache.set(stamp_key, "old stamp", 600)
        client = Client()
        client.force_login(account)
        response, routed, calls = self._measure(
            lambda: client.post(self.action, {"page": self.page})
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(CourseRegistration.objects.filter(user=account).count(), 1)
        self.assertEqual(
            calls.calls,
            ["default.get_many", "default.delete_many", "default.set_many"],
            calls,
        )
        # The invalidations still happen: nothing stale survives the POST.
        self.assertIsNone(cache.get(home_key))
        self.assertNotEqual(cache.get(stamp_key), "old stamp")
        primary = _real(routed.primary)
        self.assertLessEqual(len(primary), 3, routed.describe())
        self.assertFalse([sql for sql in primary if '"django_session"' in sql], routed.describe())
        self.assertLessEqual(len(primary) + len(self._standby(routed)), 6, routed.describe())

    def test_member_post_flushes_its_invalidations_when_the_save_fails(self) -> None:
        account = self._member("fail-cost@example.com")
        home_key = member_home_key(account.pk)
        client = Client(raise_request_exception=True)
        client.force_login(account)
        real_save = registration_flow.save_member_registration

        def save_then_fail(*args, **kwargs):
            real_save(*args, **kwargs)
            cache.set(home_key, "rebuilt from the pre-registration state", 600)
            raise RuntimeError("after the commit")

        with (
            patch(
                "courses.services.registration_flow.save_member_registration",
                side_effect=save_then_fail,
            ),
            self.assertRaises(RuntimeError),
        ):
            self._measure(lambda: client.post(self.action, {"page": self.page}))
        self.assertIsNone(cache.get(home_key))

    def test_standalone_get_reads_neither_the_campaign_nor_its_family_again(self) -> None:
        Client().get(self.solo_action)
        response, routed, calls = self._measure(lambda: Client().get(self.solo_action))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(_real(routed.primary), [], routed.describe())
        standby = self._standby(routed)
        # Before: 11.  The rest is the base template's (the social app list
        # and the canonical link's campaign and family lookup).
        self.assertLessEqual(len(standby), 4, routed.describe())
        self.assertLessEqual(len(self._family_scans(standby)), 1, routed.describe())
        self.assertFalse(
            [sql for sql in standby if 'WHERE ("courses_registrationcampaign"."is_active"' in sql],
            routed.describe(),
        )
        self.assertLessEqual(calls.total, 2, calls)
        body = response.content.decode()
        self.assertIn(self_paced.ROLLOVER_LABEL_SELF_PACED_ONLY, body)
        self.assertIn(f'value="{self_paced.INTENT_SELF_PACED}"', body)

    def test_standalone_get_stays_within_standby_budget_across_chrome_ttl_rollover(self) -> None:
        """Regression (intake a834e331): local 5 s chrome TTL rollover after setUp cache clear.

        Without clearing process-local ``MonotonicTTLCache`` entries alongside
        ``cache.clear()``, a render from a prior test ~4.99 s earlier satisfied
        the warmup GET from process memory without refilling the wiped 3600 s
        shared ``site-announcement`` / ``site-primary-navigation`` entries, and
        the measured GET a moment later expired both local entries and added
        ``cb_config_setting`` + ``core_sitenavigationmenu`` reads (6 > 4).
        """
        from core import ttl_cache
        from core.navigation import public_primary_navigation
        from core.site_settings import public_announcement

        clock = {"now": 100.0}
        with patch.object(ttl_cache, "_monotonic", lambda: clock["now"]):
            # Prior test rendered public chrome at t=100.0 (local expires_at=105.0).
            public_announcement()
            public_primary_navigation()

            # Next test starts at t=104.99: setUp clears both CACHES["default"] and TTL caches.
            clock["now"] = 104.99
            cache.clear()
            clear_all_ttl_caches()

            # Warmup GET at t=104.99 refills both local (5 s) and shared (3600 s) tiers.
            Client().get(self.solo_action)

            # Measured GET at t=105.01 (crossing the prior test's 105.0 deadline)
            # hits the fresh local tier: <= 4 standby queries and <= 2 cache calls.
            clock["now"] = 105.01
            response, routed, calls = self._measure(lambda: Client().get(self.solo_action))

            # Measured GET at t=110.5 (past the 5 s local TTL) refills from the shared
            # tier in one prefetched get_many without hitting cb_config_setting or
            # core_sitenavigationmenu on the standby.
            clock["now"] = 110.5
            later_response, later_routed, later_calls = self._measure(
                lambda: Client().get(self.solo_action)
            )

        for resp, rtd, cache_calls, max_calls in (
            (response, routed, calls, 2),
            (later_response, later_routed, later_calls, 3),
        ):
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(_real(rtd.primary), [], rtd.describe())
            standby = self._standby(rtd)
            self.assertLessEqual(len(standby), 4, rtd.describe())
            self.assertFalse(
                [
                    sql
                    for sql in standby
                    if '"cb_config_setting"' in sql or '"core_sitenavigationmenu"' in sql
                ],
                rtd.describe(),
            )
            self.assertLessEqual(cache_calls.total, max_calls, cache_calls)

    def test_new_visitor_post_for_a_campaign_without_a_cohort_reads_no_family(self) -> None:
        Client().get(self.solo_action)
        data = {
            "page": self.solo_action,
            "email": "solo-new-cost@example.com",
            "name": "Solo New",
            "country": "Germany",
            "role": CourseRegistration.Role.DATA_ENGINEER,
            "accepted_newsletter": "on",
            "rollover": "on",
        }
        response, routed, calls = self._measure(lambda: Client().post(self.solo_action, data))
        self.assertEqual(response.status_code, 302)
        standby = self._standby(routed)
        # Before: 7 (six of them the "next cohort" box's family reads).
        self.assertLessEqual(len(standby), 1, routed.describe())
        self.assertFalse(self._family_scans(standby), routed.describe())
        self.assertEqual(calls.total, 1, calls)

    def test_member_post_for_a_campaign_without_a_cohort_builds_the_box_from_cache(self) -> None:
        Client().get(self.solo_action)
        client = Client()
        client.force_login(self._member("solo-member-cost@example.com"))
        response, routed, _calls = self._measure(
            lambda: client.post(
                self.solo_action, {"page": self.solo_action, "rollover": "on", "intent": "notify"}
            )
        )
        self.assertEqual(response.status_code, 302)
        standby = self._standby(routed)
        # Before: 10.  Session, user, registrations, questionnaire check.
        self.assertLessEqual(len(standby), 4, routed.describe())
        self.assertFalse(self._family_scans(standby), routed.describe())

    def test_cold_post_campaign_reads_two_queries_for_every_binding(self) -> None:
        from courses.views.registration import _post_campaign_and_host_page, registration_page_path
        from courses.views.registration_form import NEXT_COHORT_DEFAULTS_ATTR

        def check(slug):
            with self.assertNumQueries(2):
                campaign, path = _post_campaign_and_host_page(slug)
            self.assertEqual(path, registration_page_path(campaign))
            self.assertEqual(
                getattr(campaign, NEXT_COHORT_DEFAULTS_ATTR), next_cohort_defaults(campaign)
            )
            return path

        self.assertEqual(check("cost-zoomcamp"), self.page)
        self.assertEqual(check(self.solo.slug), self.solo_action)
        self.self_paced.registration_url = f"https://example.org/register/{self.solo.slug}/"
        self.self_paced.save(update_fields=["registration_url"])
        self.assertEqual(check(self.solo.slug), reverse("course_family", args=[self.solo.slug]))
        RegistrationCampaign.objects.create(slug="rival", current_course=self.self_paced)
        self.assertEqual(check(self.solo.slug), self.solo_action)
        self.assertEqual(check("rival"), reverse("course_family", args=[self.solo.slug]))

    def test_promoted_family_wins_without_fallback_scans(self) -> None:
        from courses.services.registration_campaigns import hosting_family

        campaign = RegistrationCampaign.objects.select_related("current_course__course").get(
            slug="cost-zoomcamp"
        )
        assert campaign.current_course is not None
        with self.assertNumQueries(2):
            self.assertEqual(hosting_family(campaign), campaign.current_course.course)

    def test_next_cohort_box_reads_newest_and_open_editions_together(self) -> None:
        Cohort.objects.create(
            course=self.self_paced.course,
            slug="solo-new-live",
            title="New live edition",
            year=2028,
            visible=True,
        )
        with self.assertNumQueries(3):
            self.assertEqual(
                next_cohort_defaults(self.solo),
                (self_paced.ROLLOVER_LABEL, self_paced.INTENT_SELF_PACED),
            )

    def test_cached_box_matches_the_service_and_follows_a_cohort_write(self) -> None:
        self.assertEqual(
            next_cohort_defaults(self.solo),
            (self_paced.rollover_label(self.solo), self_paced.default_intent(self.solo)),
        )
        self.assertIsNone(
            next_cohort_defaults(RegistrationCampaign.objects.get(slug="cost-zoomcamp"))
        )
        first = Client().get(self.solo_action).content.decode()
        self.assertIn(f'value="{self_paced.INTENT_SELF_PACED}"', first)
        # The self-paced edition closes: the next render offers "notify".
        self.self_paced.finished = True
        self.self_paced.save(update_fields=["finished"])
        second = Client().get(self.solo_action).content.decode()
        self.assertIn(f'value="{self_paced.INTENT_NOTIFY}"', second)
        self.assertIn(self_paced.ROLLOVER_LABEL_SELF_PACED_ONLY, second)

    def test_confirmed_one_click_member_post_stays_within_deep_sql_budget(self) -> None:
        from courses.views.registration_panel import FLASH_COOKIE

        warm_account = self._member("warm-deep@example.com")
        EmailVerification.objects.create(
            email_normalized=warm_account.email,
            confirmed_at=timezone.now(),
            confirmed_by=EmailVerification.Method.BACKFILL,
        )
        warm = Client()
        warm.force_login(warm_account)
        self._measure(lambda: warm.post(self.action, {"page": self.page}))
        event_schema_version()

        account = self._member("confirmed-deep@example.com")
        EmailVerification.objects.create(
            email_normalized=account.email,
            confirmed_at=timezone.now(),
            confirmed_by=EmailVerification.Method.BACKFILL,
        )
        client = Client()
        client.force_login(account)
        response, routed, calls = self._measure(
            lambda: client.post(self.action, {"page": self.page})
        )
        self.assertEqual(response.status_code, 302)
        primary = _real(routed.primary)
        standby = self._standby(routed)
        self.assertLessEqual(len(primary), 2, routed.describe())
        self.assertLessEqual(len(primary) + len(standby), 5, routed.describe())
        self.assertEqual(
            [sql.split('"')[1] for sql in primary if sql.startswith("INSERT")],
            ["courses_courseregistration", "cb_jobs_jobintent"],
            routed.describe(),
        )
        self.assertFalse([sql for sql in primary if '"django_session"' in sql], routed.describe())
        self.assertIn(FLASH_COOKIE, response.cookies)
        self.assertEqual(
            calls.calls,
            ["default.get_many", "default.delete_many", "default.set_many"],
            calls,
        )
        registration = CourseRegistration.objects.get(user=account)
        self.assertTrue(registration.email_confirmed)
        self.assertEqual(registration.status, CourseRegistration.Status.APPROVED)

    def test_confirmed_member_post_with_signup_events_coalesces_job_intents(self) -> None:
        import uuid

        from community_base.events.models import Event, EventHost, Host

        from event_registrants.models import CohortSignupEvents
        from events.identity import encode_event_tags

        cohort = Cohort.objects.get(slug="cost-zoomcamp-2027")
        with transaction.atomic():
            event = Event.objects.create(
                content_id=uuid.uuid4(),
                public_id=9510,
                slug="cost-kickoff-2027",
                title="Cost Kickoff",
                start_datetime=timezone.now() + timedelta(days=30),
                status="upcoming",
                description="Kickoff session.",
                tags=encode_event_tags(event_type="webinar", season=None, episode=None),
            )
            EventHost.objects.create(
                event=event,
                host=Host.objects.create(name="Jane Doe", slug="cost-kickoff-speaker"),
                role="speaker",
            )
        CohortSignupEvents.objects.create(cohort=cohort, kickoff_event=event)

        warm_account = self._member("warm-events@example.com")
        EmailVerification.objects.create(
            email_normalized=warm_account.email,
            confirmed_at=timezone.now(),
            confirmed_by=EmailVerification.Method.BACKFILL,
        )
        warm = Client()
        warm.force_login(warm_account)
        self._measure(lambda: warm.post(self.action, {"page": self.page}))
        event_schema_version()

        account = self._member("events-deep@example.com")
        EmailVerification.objects.create(
            email_normalized=account.email,
            confirmed_at=timezone.now(),
            confirmed_by=EmailVerification.Method.BACKFILL,
        )
        client = Client()
        client.force_login(account)
        response, routed, _calls = self._measure(
            lambda: client.post(self.action, {"page": self.page})
        )
        self.assertEqual(response.status_code, 302)
        primary = _real(routed.primary)
        standby = self._standby(routed)
        self.assertLessEqual(len(primary), 2, routed.describe())
        self.assertLessEqual(len(primary) + len(standby), 5, routed.describe())
        self.assertEqual(
            len([sql for sql in primary if '"cb_jobs_jobintent"' in sql]),
            1,
            routed.describe(),
        )

    def test_post_then_standalone_get_writes_no_session_and_shows_registered_heading(self) -> None:
        from courses.views.registration_panel import FLASH_COOKIE

        Client().get(self.solo_action)
        account = self._member("solo-flash-deep@example.com")
        EmailVerification.objects.create(
            email_normalized=account.email,
            confirmed_at=timezone.now(),
            confirmed_by=EmailVerification.Method.BACKFILL,
        )
        client = Client()
        client.force_login(account)
        post_resp, post_routed, _ = self._measure(
            lambda: client.post(
                self.solo_action, {"page": self.solo_action, "rollover": "on", "intent": "notify"}
            )
        )
        self.assertEqual(post_resp.status_code, 302)
        self.assertFalse(
            [sql for sql in _real(post_routed.primary) if '"django_session"' in sql],
            post_routed.describe(),
        )
        # Simulate the standby having replayed the POST's commit.
        client.cookies.pop("_dtc_rw", None)
        get_resp, get_routed, _ = self._measure(lambda: client.get(self.solo_action))
        self.assertEqual(get_resp.status_code, 200)
        self.assertEqual(_real(get_routed.primary), [], get_routed.describe())
        self.assertContains(get_resp, "You&#x27;re registered for Solo Cost")
        self.assertEqual(get_resp.cookies[FLASH_COOKIE].value, "")

    def test_repeat_cross_sell_click_get_writes_no_session(self) -> None:
        account = self._member("xsell-repeat@example.com")
        client = Client()
        client.force_login(account)
        url = f"{self.action}?src=xsell&from=other"
        first = client.get(url)
        self.assertEqual(first.status_code, 301)
        event_schema_version()
        client.cookies.pop("_dtc_rw", None)
        second, routed, _ = self._measure(lambda: client.get(url))
        self.assertEqual(second.status_code, 301)
        self.assertEqual(_real(routed.primary), [], routed.describe())

    def _prior_other_registration(
        self, account: User, *, accepted_newsletter: bool = False
    ) -> CourseRegistration:
        return CourseRegistration.objects.create(
            campaign=self.other_campaign,
            course=self.other_cohort,
            user=account,
            email=account.email,
            email_normalized=account.email.lower(),
            email_confirmed=True,
            accepted_newsletter=accepted_newsletter,
        )

    def _confirm_email(self, email: str) -> None:
        EmailVerification.objects.get_or_create(
            email_normalized=email.lower(),
            defaults={
                "confirmed_at": timezone.now() - timedelta(days=1),
                "confirmed_by": EmailVerification.Method.BACKFILL,
            },
        )

    def test_confirmed_member_with_prior_registrations_stays_within_budget(self) -> None:
        warm = Client()
        warm_account = self._member("warm-prior-dbp@example.com")
        self._confirm_email(warm_account.email)
        warm.force_login(warm_account)
        self._measure(lambda: warm.post(self.action, {"page": self.page}))
        event_schema_version()

        account = self._member("prior-dbp@example.com")
        self._confirm_email(account.email)
        self._prior_other_registration(account)
        client = Client()
        client.force_login(account)
        response, routed, calls = self._measure(
            lambda: client.post(self.action, {"page": self.page})
        )
        self.assertEqual(response.status_code, 302)
        primary = _real(routed.primary)
        standby = self._standby(routed)
        self.assertLessEqual(len(primary), 2, routed.describe())
        self.assertLessEqual(len(primary) + len(standby), 5, routed.describe())
        self.assertEqual(
            calls.calls,
            ["default.get_many", "default.delete_many", "default.set_many"],
            calls,
        )
        all_sql = [*standby, *primary]
        self.assertFalse(
            [s for s in all_sql if s.startswith('SELECT "courses_courseregistration"')],
            routed.describe(),
        )
        self.assertFalse(
            [
                s
                for s in all_sql
                if '"events_eventregistration"' in s and 'FROM "accounts_user"' not in s
            ],
            routed.describe(),
        )
        reg = CourseRegistration.objects.get(user=account, campaign__slug="cost-zoomcamp")
        self.assertTrue(reg.email_confirmed)

    def test_confirmed_member_self_paced_post_batches_enrollment_within_budget(self) -> None:
        warm = Client()
        warm_account = self._member("warm-sp-dbp@example.com")
        self._confirm_email(warm_account.email)
        warm.force_login(warm_account)
        self._measure(
            lambda: warm.post(
                self.solo_action,
                {"page": self.solo_action, "rollover": "on", "intent": "self_paced"},
            )
        )
        event_schema_version()

        account = self._member("sp-dbp@example.com")
        self._confirm_email(account.email)
        self._prior_other_registration(account)
        client = Client()
        client.force_login(account)
        response, routed, calls = self._measure(
            lambda: client.post(
                self.solo_action,
                {"page": self.solo_action, "rollover": "on", "intent": "self_paced"},
            )
        )
        self.assertEqual(response.status_code, 302)
        primary = _real(routed.primary)
        standby = self._standby(routed)
        # PostgreSQL coalesces the self-paced Enrollment INSERT into the
        # JobIntent WITH CTE (2 primary / 5 total); SQLite runs them separately.
        expected_primary = 2 if connection.vendor == "postgresql" else 3
        expected_total = 5 if connection.vendor == "postgresql" else 6
        self.assertLessEqual(len(primary), expected_primary, routed.describe())
        self.assertLessEqual(len(primary) + len(standby), expected_total, routed.describe())
        self.assertEqual(
            calls.calls,
            ["default.get_many", "default.delete_many", "default.set_many"],
            calls,
        )
        self.assertTrue(Enrollment.objects.filter(student=account, course=self.self_paced).exists())
        reg = CourseRegistration.objects.get(user=account, campaign=self.solo)
        self.assertIsNone(reg.course_id)
        self.assertTrue(reg.rollover)
        self.assertTrue(reg.email_confirmed)

    def test_confirmed_member_undecided_newsletter_avoids_event_registration_query(self) -> None:
        from allauth.socialaccount.models import SocialAccount
        from community_base.mail.models import EmailDelivery

        from accounts.services.newsletter_consent import CONFIRM_MAIL_HANDLER

        warm = Client()
        warm_account = self._member("warm-nl-dbp@example.com")
        self._confirm_email(warm_account.email)
        warm.force_login(warm_account)
        self._measure(lambda: warm.post(self.action, {"page": self.page}))
        event_schema_version()

        # Member with newsletter_subscribed=False who already ticked it on a prior course.
        decided = self._member("nl-decided-dbp@example.com")
        decided.newsletter_subscribed = False
        decided.save(update_fields=["newsletter_subscribed"])
        self._confirm_email(decided.email)
        self._prior_other_registration(decided, accepted_newsletter=True)
        c1 = Client()
        c1.force_login(decided)
        resp1, routed1, calls1 = self._measure(lambda: c1.post(self.action, {"page": self.page}))
        self.assertEqual(resp1.status_code, 302)
        self.assertLessEqual(len(_real(routed1.primary)), 2, routed1.describe())
        self.assertLessEqual(
            len(_real(routed1.primary)) + len(self._standby(routed1)), 5, routed1.describe()
        )
        self.assertLessEqual(calls1.total, 3, calls1)
        self.assertFalse(
            [
                s
                for s in (*self._standby(routed1), *routed1.primary)
                if '"events_eventregistration"' in s and 'FROM "accounts_user"' not in s
            ],
            routed1.describe(),
        )

        # A provider-verified member's explicit opt-in needs no confirmation mail.
        social_member = self._member("nl-social-dbp@example.com")
        social_member.newsletter_subscribed = False
        social_member.save(update_fields=["newsletter_subscribed"])
        SocialAccount.objects.create(user=social_member, provider="google", uid="nl-social-dbp")
        self._confirm_email(social_member.email)
        self._prior_other_registration(social_member, accepted_newsletter=False)
        c2 = Client()
        c2.force_login(social_member)
        resp2, routed2, calls2 = self._measure(
            lambda: c2.post(self.action, {"page": self.page, "accepted_newsletter": "on"})
        )
        self.assertEqual(resp2.status_code, 302)
        self.assertLessEqual(calls2.total, 3, calls2)
        self.assertFalse(
            [
                s
                for s in (*self._standby(routed2), *routed2.primary)
                if '"cb_mail_emaildelivery"' in s
            ],
            routed2.describe(),
        )
        self.assertFalse(EmailDelivery.objects.exists())
        social_member.refresh_from_db()
        self.assertTrue(social_member.newsletter_subscribed)
        self.assertFalse(
            JobIntent.objects.filter(
                handler=CONFIRM_MAIL_HANDLER, payload={"user_id": social_member.pk}
            ).exists()
        )

    def test_confirmed_member_with_invite_referrer_stamps_referrer_in_insert(self) -> None:
        import time

        from courses.services import invite_links

        inviter = self._member("inviter-dbp@example.com")
        self._confirm_email(inviter.email)
        inviter_client = Client()
        inviter_client.force_login(inviter)
        self._measure(lambda: inviter_client.post(self.action, {"page": self.page}))
        event_schema_version()
        inviter_reg = CourseRegistration.objects.get(user=inviter, campaign__slug="cost-zoomcamp")

        invitee = self._member("invitee-dbp@example.com")
        self._confirm_email(invitee.email)
        self._prior_other_registration(invitee)
        client = Client()
        client.force_login(invitee)
        campaign = RegistrationCampaign.objects.get(slug="cost-zoomcamp")
        session = client.session
        session[invite_links.SESSION_KEY] = {
            str(campaign.pk): {"registration": inviter_reg.pk, "at": int(time.time())}
        }
        session.save()

        response, routed, calls = self._measure(
            lambda: client.post(self.action, {"page": self.page})
        )
        self.assertEqual(response.status_code, 302)
        primary = _real(routed.primary)
        self.assertFalse(
            [s for s in primary if s.startswith('UPDATE "courses_courseregistration"')],
            routed.describe(),
        )
        self.assertLessEqual(calls.total, 3, calls)
        reg = CourseRegistration.objects.get(user=invitee, campaign=campaign)
        self.assertEqual(reg.referred_by_id, inviter_reg.pk)
        self.assertNotIn(str(campaign.pk), client.session.get(invite_links.SESSION_KEY, {}))

    def test_redirect_to_onboarding_member_avoids_redundant_queries(self) -> None:
        from onboarding.entry import SESSION_CARRY

        warm = Client()
        warm_account = self._member("warm-onb-dbp@example.com")
        self._confirm_email(warm_account.email)
        warm.force_login(warm_account)
        self._measure(lambda: warm.post(self.action, {"page": self.page}))

        account = User.objects.create_user(
            username="onb-dbp@example.com",
            email="onb-dbp@example.com",
            password="pw",
            newsletter_subscribed=False,
        )
        EmailAddress.objects.create(user=account, email=account.email, verified=True, primary=True)
        LearnerProfile.objects.create(
            user=account,
            certificate_name="Onb Member",
            country="Canada",
            region="North America",
            registration_role=CourseRegistration.Role.DATA_SCIENTIST,
            profile_confirmed_at=timezone.now() - timedelta(days=1),
            about_me="",
        )
        self._prior_other_registration(account, accepted_newsletter=False)
        client = Client()
        client.force_login(account)
        response, routed, calls = self._measure(
            lambda: client.post(self.action, {"page": self.page, "accepted_newsletter": "on"})
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/onboarding/course/")
        primary = _real(routed.primary)
        standby = self._standby(routed)
        self.assertEqual(len(primary), 1, routed.describe())
        self.assertLessEqual(len(primary) + len(standby), 3, routed.describe())
        self.assertLessEqual(calls.total, 1, calls)
        all_sql = [*standby, *primary]
        self.assertFalse(
            [s for s in all_sql if s.startswith('SELECT "courses_courseregistration"')],
            routed.describe(),
        )
        self.assertFalse(
            [
                s
                for s in all_sql
                if '"events_eventregistration"' in s and 'FROM "accounts_user"' not in s
            ],
            routed.describe(),
        )
        carried = (client.session.get(SESSION_CARRY) or {}).get("course")
        self.assertIsNotNone(carried)
        assert carried is not None
        self.assertEqual(carried["context"]["campaign"], "cost-zoomcamp")
        self.assertIs(carried["newsletter"], True)
