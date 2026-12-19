"""Query budgets for ``POST``/``GET /accounts/welcome/`` (speed intake).

The welcome POST used to spend ~14 primary statements per request
(``db_n=14.4``, ``dbp_n=14.3`` in prod): a full-row learner-profile write
that always re-ran the leaderboard's public-course rescan, a
``SocialAccount`` lookup before the cheapest password check, a provider
lookup on every GET even when both prefill targets were already filled, and
the newsletter checks after the first write (primary) instead of before it
(standby).  These tests pin the leaner shape:

* an update that leaves the certificate name alone writes only the changed
  columns plus the derived region and the confirmation stamp, so the
  leaderboard rescan query does not run;
* a changed name still rescans (the invalidation must not be lost);
* the address proof uses a single verified-email lookup for any account;
* a reused pre-write confirmation performs no further reads;
* a complete profile skips the provider lookup on GET;
* the route reads the standby until its first write.
"""

from __future__ import annotations

from unittest import mock

from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from django.conf import settings
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import User
from accounts.services.newsletter_consent import (
    email_signup_already_confirmed,
    record_signup_email_choice,
)
from accounts.views.welcome import _social_prefill_initial
from courses.models.learner_profile import LearnerProfile

PROFILE = {
    "certificate_name": "Nia Newcomer",
    "country": "Germany",
    "registration_role": "data_analyst",
    "company_name": "",
    "years_experience": "",
    "github_url": "",
    "linkedin_url": "",
    "personal_website_url": "",
    "about_me": "",
}


def _tables(ctx) -> list[str]:
    return [query["sql"] for query in ctx.captured_queries]


def _touches(sql_statements, *fragments) -> bool:
    haystack = " ".join(sql_statements)
    return any(fragment in haystack for fragment in fragments)


class WelcomePostQueryBudgetTests(TestCase):
    def _login(self, **kwargs) -> User:
        user = User.objects.create_user(
            username=kwargs.pop("username", "budget-welcome@example.invalid"),
            email=kwargs.pop("email", "budget-welcome@example.invalid"),
            password="pw-123456789",
        )
        self.client.force_login(user)
        return user

    def test_normal_save_is_session_user_profile_write_and_rescan(self) -> None:
        user = self._login()

        with CaptureQueriesContext(connection) as captured:
            response = self.client.post(reverse("account_welcome"), PROFILE)

        self.assertEqual(response.status_code, 302)
        statements = _tables(captured)
        # Session read, signed-in user read, the profile INSERT, and the
        # leaderboard's public-course rescan on the new name.
        self.assertLessEqual(len(statements), 5, statements)
        inserts = [sql for sql in statements if 'INTO "courses_learnerprofile"' in sql]
        self.assertEqual(len(inserts), 1, statements)
        self.assertTrue(_touches(statements, "courses_enrollment"), statements)
        user.refresh_from_db()
        self.assertIsNotNone(user.learner_profile.profile_confirmed_at)

    def test_update_with_unchanged_name_skips_the_rescan(self) -> None:
        user = self._login()
        LearnerProfile.objects.create(
            user=user,
            certificate_name=PROFILE["certificate_name"],
            country=PROFILE["country"],
            registration_role=PROFILE["registration_role"],
        )

        with CaptureQueriesContext(connection) as captured:
            response = self.client.post(reverse("account_welcome"), PROFILE)

        self.assertEqual(response.status_code, 302)
        statements = _tables(captured)
        self.assertFalse(_touches(statements, "courses_enrollment"), statements)
        updates = [sql for sql in statements if sql.startswith('UPDATE "courses_learnerprofile"')]
        self.assertEqual(len(updates), 1, statements)
        # Only the confirmation stamp changed: nothing else is rewritten.
        self.assertIn("profile_confirmed_at", updates[0])
        self.assertNotIn("certificate_name", updates[0])

    def test_update_with_changed_name_still_rescans(self) -> None:
        user = self._login()
        LearnerProfile.objects.create(
            user=user,
            certificate_name="Old Name",
            country=PROFILE["country"],
            registration_role=PROFILE["registration_role"],
        )

        with CaptureQueriesContext(connection) as captured:
            response = self.client.post(
                reverse("account_welcome"),
                {**PROFILE, "certificate_name": "New Name"},
            )

        self.assertEqual(response.status_code, 302)
        statements = _tables(captured)
        # The leaderboard must still learn about the renamed member.
        self.assertTrue(_touches(statements, "courses_enrollment"), statements)

    def test_onboarding_pending_post_has_a_bounded_shape(self) -> None:
        user = self._login(username="pending@example.invalid", email="pending@example.invalid")
        EmailAddress.objects.create(user=user, email=user.email, verified=False, primary=True)

        with self.captureOnCommitCallbacks(execute=True):
            with CaptureQueriesContext(connection) as captured:
                response = self.client.post(
                    reverse("account_welcome"),
                    {"onboarding": "1", "newsletter": "on", **PROFILE},
                )

        self.assertEqual(response.status_code, 302)
        statements = _tables(captured)
        # Test runs the sync job backend inline, so the durable mail submit
        # and its retry sweep run on this thread too; prod (relay/async)
        # submits off-thread.  The shape that matters: one profile INSERT, no
        # profile SELECT, and one user UPDATE.
        # No standalone profile read: the signed-in user query already
        # joins the row in (SessionUserJoinTests pins that join).
        reads = [sql for sql in statements if 'FROM "courses_learnerprofile"' in sql]
        self.assertEqual(reads, [], statements)
        inserts = [sql for sql in statements if 'INTO "courses_learnerprofile"' in sql]
        self.assertEqual(len(inserts), 1, statements)
        user_updates = [sql for sql in statements if 'UPDATE "accounts_user"' in sql]
        self.assertEqual(len(user_updates), 1, statements)
        self.assertLessEqual(len(statements), 27, statements)

    def test_welcome_route_reads_the_standby_until_it_writes(self) -> None:
        self.assertIn("account_welcome", settings.DB_REPLICA_UNTIL_WRITE_URL_NAMES)

    def test_invalid_onboarding_post_reuses_profile_read(self) -> None:
        self._login(username="optout@example.invalid", email="optout@example.invalid")

        with CaptureQueriesContext(connection) as captured:
            response = self.client.post(
                reverse("account_welcome"),
                {"onboarding": "1", **PROFILE},
            )

        self.assertEqual(response.status_code, 200)
        statements = _tables(captured)
        self.assertFalse(
            _touches(statements, "socialaccount_socialaccount", "account_emailaddress"),
            statements,
        )
        profile_reads = [sql for sql in statements if 'FROM "courses_learnerprofile"' in sql]
        self.assertEqual(profile_reads, [], statements)
        user_updates = [sql for sql in statements if 'UPDATE "accounts_user"' in sql]
        self.assertEqual(user_updates, [], statements)


class WelcomeGetQueryBudgetTests(TestCase):
    def _login(self) -> User:
        user = User.objects.create_user(
            username="budget-welcome-get@example.invalid",
            email="budget-welcome-get@example.invalid",
            password="pw-123456789",
        )
        self.client.force_login(user)
        return user

    def test_get_skips_the_provider_lookup_when_prefill_is_full(self) -> None:
        user = self._login()
        LearnerProfile.objects.create(
            user=user,
            certificate_name="Nia Newcomer",
            country="Germany",
            registration_role="data_analyst",
            github_url="https://github.com/nia",
        )
        self.client.get(reverse("account_welcome"))  # warm the process caches

        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(reverse("account_welcome"))

        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            _touches(_tables(captured), "socialaccount_socialaccount"),
            _tables(captured),
        )

    def test_get_still_prefills_a_blank_field_from_the_provider(self) -> None:
        user = self._login()
        SocialAccount.objects.create(
            user=user,
            provider="github",
            uid="g-1",
            extra_data={"html_url": "https://github.com/nia"},
        )

        profile = LearnerProfile(user=user)
        initial = _social_prefill_initial(user, profile)

        self.assertEqual(initial.get("github_url"), "https://github.com/nia")


class NewsletterConfirmationCheckTests(TestCase):
    def test_passwordless_account_reuses_its_verified_address_in_one_query(self) -> None:
        user = User.objects.create_user(
            username="social-check@example.invalid", email="social-check@example.invalid"
        )
        user.set_unusable_password()
        user.save()
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)

        with CaptureQueriesContext(connection) as captured:
            confirmed = email_signup_already_confirmed(user)

        self.assertTrue(confirmed)
        statements = _tables(captured)
        self.assertEqual(len(statements), 1, statements)
        self.assertTrue(_touches(statements, "account_emailaddress"), statements)
        self.assertFalse(_touches(statements, "socialaccount_socialaccount"), statements)

    def test_reused_confirmation_performs_no_further_reads(self) -> None:
        user = User.objects.create_user(
            username="reused-check@example.invalid",
            email="reused-check@example.invalid",
            password="pw-123456789",
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)

        with self.captureOnCommitCallbacks(execute=True):
            with CaptureQueriesContext(connection) as captured:
                state = record_signup_email_choice(user, subscribe=True, already_confirmed=True)

        self.assertEqual(state, "active")
        self.assertFalse(
            _touches(
                _tables(captured),
                "socialaccount_socialaccount",
                "account_emailaddress",
            ),
            _tables(captured),
        )

    def test_opt_out_when_already_off_performs_no_write(self) -> None:
        user = User.objects.create_user(
            username="optout-noop@example.invalid",
            email="optout-noop@example.invalid",
            password="pw-123456789",
        )

        with CaptureQueriesContext(connection) as captured:
            state = record_signup_email_choice(user, subscribe=False)

        self.assertEqual(state, "off")
        self.assertEqual(captured.captured_queries, [])


class WelcomeStandbyMissRecoveryTests(TransactionTestCase):
    def test_standby_miss_inserts_then_updates_the_primary_row(self) -> None:
        user = User.objects.create_user(
            username="miss@example.invalid",
            email="miss@example.invalid",
            password="pw-123456789",
        )
        LearnerProfile.objects.create(
            user=user,
            certificate_name="Old Name",
            country="Germany",
            registration_role="data_analyst",
        )
        self.client.force_login(user)

        # The pre-write profile read rode a lagging standby: the bound
        # instance is unsaved while the row exists on the primary.
        with mock.patch(
            "accounts.views.welcome._unbound_or_existing_profile",
            return_value=LearnerProfile(user=user),
        ):
            response = self.client.post(
                reverse("account_welcome"),
                {**PROFILE, "certificate_name": "Recovered Name"},
            )

        self.assertEqual(response.status_code, 302)
        profile = LearnerProfile.objects.get(user=user)
        self.assertEqual(profile.certificate_name, "Recovered Name")
        self.assertEqual(LearnerProfile.objects.filter(user=user).count(), 1)


class SmallAccountsPostBudgetsTests(TransactionTestCase):
    """Primary-statement and no-op write budgets for welcome, confirm, and home dismiss."""

    def _relay_settings(self) -> dict:
        return {**settings.COMMUNITY_BASE, "JOBS_BACKEND": "relay", "RELAY_SUBMIT_ASYNC": True}

    def test_welcome_unverified_onboarding_defers_confirmation_mail_to_one_job_intent(self) -> None:
        from community_base.jobs.models import JobIntent
        from community_base.jobs.runner import run_intent
        from community_base.mail.models import EmailDelivery
        from django.test import override_settings

        from accounts.services.newsletter_consent import CONFIRM_MAIL_HANDLER
        from accounts.tests.test_signin_phases import routed_statements
        from accounts.views.verification_sent import VERIFICATION_SENT_SESSION_KEY

        user = User.objects.create_user(
            username="deferred-mail@example.invalid",
            email="deferred-mail@example.invalid",
        )
        user.set_unusable_password()
        user.save()
        self.client.force_login(user)

        with (
            override_settings(COMMUNITY_BASE=self._relay_settings()),
            mock.patch("core.db_router.primary_wal_lsn", return_value="0/1"),
            mock.patch("core.db_router.replica_has_replayed", return_value=True),
            mock.patch("community_base.jobs.dispatch._best_effort_submit"),
            routed_statements() as routed,
        ):
            response = self.client.post(
                reverse("account_welcome"),
                {"onboarding": "1", "newsletter": "on", **PROFILE},
            )

        self.assertEqual(response.status_code, 302)
        primary = [sql for sql in routed.primary if sql.strip().upper() != "BEGIN"]
        self.assertLessEqual(len(primary), 5, routed.describe())
        self.assertFalse(
            _touches(primary, "cb_mail_emaildelivery", "core_mailtemplatepublication", "SAVEPOINT"),
            routed.describe(),
        )

        # Running the queued durable job produces the exact same confirmation delivery.
        intent = JobIntent.objects.get(handler=CONFIRM_MAIL_HANDLER)
        run_intent(intent.id)
        self.assertTrue(
            EmailDelivery.objects.filter(
                recipient_email=user.email, template_key="newsletter-confirm"
            ).exists()
        )
        original_session_state = self.client.session[VERIFICATION_SENT_SESSION_KEY]
        LearnerProfile.objects.filter(user=user).update(company_name="Previous company")

        # Repeat submit while already pending skips the user UPDATE and second job.
        with (
            override_settings(COMMUNITY_BASE=self._relay_settings()),
            mock.patch("core.db_router.primary_wal_lsn", return_value="0/1"),
            mock.patch("core.db_router.replica_has_replayed", return_value=True),
            mock.patch("community_base.jobs.dispatch._best_effort_submit"),
            routed_statements() as repeat_routed,
        ):
            repeat = self.client.post(
                reverse("account_welcome"),
                {"onboarding": "1", "newsletter": "on", **PROFILE},
            )

        self.assertEqual(repeat.status_code, 302)
        repeat_primary = [sql for sql in repeat_routed.primary if sql.strip().upper() != "BEGIN"]
        self.assertFalse(
            _touches(repeat_primary, 'UPDATE "accounts_user"', "cb_jobs_jobintent"),
            repeat_routed.describe(),
        )
        self.assertFalse(
            _touches(repeat_primary, 'UPDATE "django_session"'), repeat_routed.describe()
        )
        self.assertEqual(self.client.session[VERIFICATION_SENT_SESSION_KEY], original_session_state)
        profile = LearnerProfile.objects.get(user=user)
        self.assertEqual(profile.company_name, PROFILE["company_name"])
        self.assertIsNotNone(profile.profile_confirmed_at)

        # A newer confirmation sent from another browser invalidates this timer.
        session = self.client.session
        session[VERIFICATION_SENT_SESSION_KEY] = {**original_session_state, "sent_at": 1}
        session.save()
        with mock.patch("community_base.jobs.dispatch._best_effort_submit"):
            stale_timer = self.client.post(
                reverse("account_welcome"),
                {"onboarding": "1", "newsletter": "on", **PROFILE},
            )
        self.assertEqual(stale_timer.status_code, 302)
        self.assertGreater(self.client.session[VERIFICATION_SENT_SESSION_KEY]["sent_at"], 1)

        # A different return destination is a session change and must persist.
        with mock.patch("community_base.jobs.dispatch._best_effort_submit"):
            changed_next = self.client.post(
                reverse("account_welcome"),
                {"onboarding": "1", "newsletter": "on", "next": "/courses/", **PROFILE},
            )
        self.assertEqual(changed_next.status_code, 302)
        self.assertEqual(
            self.client.session[VERIFICATION_SENT_SESSION_KEY]["next_url"], "/courses/"
        )
        self.assertEqual(JobIntent.objects.filter(handler=CONFIRM_MAIL_HANDLER).count(), 1)

    def test_newsletter_confirm_reads_registrations_on_standby_before_writing(self) -> None:
        from django.test import override_settings

        from accounts.services.newsletter_consent import confirmation_token
        from accounts.tests.test_signin_phases import routed_statements

        user = User.objects.create_user(
            username="confirm-standby@example.invalid",
            email="confirm-standby@example.invalid",
        )
        user.set_unusable_password()
        user.save()
        token = confirmation_token(user)
        # Warm render caches.
        self.client.get(reverse("newsletter_confirm"), {"token": "invalid"})

        with (
            override_settings(COMMUNITY_BASE=self._relay_settings()),
            mock.patch("core.db_router.primary_wal_lsn", return_value="0/1"),
            mock.patch("core.db_router.replica_has_replayed", return_value=True),
            mock.patch("community_base.jobs.dispatch._best_effort_submit"),
            routed_statements() as routed,
        ):
            response = self.client.get(reverse("newsletter_confirm"), {"token": token})

        self.assertEqual(response.status_code, 200)
        primary = [sql for sql in routed.primary if sql.strip().upper() != "BEGIN"]
        self.assertLessEqual(len(primary), 2, routed.describe())
        self.assertFalse(_touches(primary, "courses_courseregistration"), routed.describe())

    def test_home_dismiss_repeat_same_key_skips_write_and_primary_pin(self) -> None:
        from core.db_router import READ_YOUR_OWN_WRITES_COOKIE

        user = User.objects.create_user(
            username="dismiss-noop@example.invalid",
            email="dismiss-noop@example.invalid",
            password="pw-123456789",
        )
        self.client.force_login(user)

        first = self.client.post(
            reverse("dismiss_home_item"), {"key": "getting_started_skip_profile"}
        )
        self.assertEqual(first.status_code, 302)
        self.client.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)

        with CaptureQueriesContext(connection) as captured:
            repeat = self.client.post(
                reverse("dismiss_home_item"), {"key": "getting_started_skip_profile"}
            )

        self.assertEqual(repeat.status_code, 302)
        self.assertFalse(
            _touches(_tables(captured), 'UPDATE "accounts_user"'),
            _tables(captured),
        )
        self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, repeat.cookies)

    def test_home_dismiss_reads_auth_from_standby_and_uses_at_most_two_primary_sql(self) -> None:
        from accounts.tests.test_signin_phases import routed_statements
        from core.db_router import READ_YOUR_OWN_WRITES_COOKIE

        self.assertIn("dismiss_home_item", settings.DB_REPLICA_UNTIL_WRITE_URL_NAMES)

        user = User.objects.create_user(
            username="dismiss-standby@example.invalid",
            email="dismiss-standby@example.invalid",
            password="pw-123456789",
            home_dismissals={"getting_started_skip_course": True},
        )
        self.client.force_login(user)

        with (
            mock.patch("core.db_router.primary_wal_lsn", return_value="0/1"),
            mock.patch("core.db_router.replica_has_replayed", return_value=True),
            routed_statements() as routed,
        ):
            response = self.client.post(
                reverse("dismiss_home_item"), {"key": "getting_started_skip_profile"}
            )

        self.assertEqual(response.status_code, 302)
        self.assertIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)
        primary = [sql for sql in routed.primary if sql.strip().upper() != "BEGIN"]
        standby = [sql for alias, sql in routed.statements if alias == "standby"]
        self.assertLessEqual(len(primary), 2, routed.describe())
        self.assertFalse(_touches(primary, "django_session"), routed.describe())
        self.assertTrue(_touches(standby, "django_session"), routed.describe())
        self.assertTrue(_touches(standby, "accounts_user"), routed.describe())

        user.refresh_from_db()
        self.assertEqual(
            user.home_dismissals,
            {
                "getting_started_skip_course": True,
                "getting_started_skip_profile": True,
            },
        )

        # With the pin cookie retained and standby replayed, repeat dismiss and invalid
        # key both do 0 primary SQL.
        self.assertIn(READ_YOUR_OWN_WRITES_COOKIE, self.client.cookies)
        with (
            mock.patch("core.db_router.primary_wal_lsn", return_value="0/1"),
            mock.patch("core.db_router.replica_has_replayed", return_value=True),
            routed_statements() as repeat_routed,
        ):
            repeat = self.client.post(
                reverse("dismiss_home_item"), {"key": "getting_started_skip_profile"}
            )
        self.assertEqual(repeat.status_code, 302)
        self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, repeat.cookies)
        repeat_primary = [sql for sql in repeat_routed.primary if sql.strip().upper() != "BEGIN"]
        self.assertEqual(repeat_primary, [], repeat_routed.describe())

        with (
            mock.patch("core.db_router.primary_wal_lsn", return_value="0/1"),
            mock.patch("core.db_router.replica_has_replayed", return_value=True),
            routed_statements() as invalid_routed,
        ):
            invalid = self.client.post(reverse("dismiss_home_item"), {"key": "not_a_real_key"})
        self.assertEqual(invalid.status_code, 400)
        self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, invalid.cookies)
        invalid_primary = [sql for sql in invalid_routed.primary if sql.strip().upper() != "BEGIN"]
        self.assertEqual(invalid_primary, [], invalid_routed.describe())

        # While standby replay is pending (replica_has_replayed=False), the retained
        # pin cookie intentionally keeps auth reads on primary (read-your-own-writes),
        # while repeat/invalid POSTs still perform zero writes.
        with (
            mock.patch("core.db_router.primary_wal_lsn", return_value="0/1"),
            mock.patch("core.db_router.replica_has_replayed", return_value=False),
            routed_statements() as pinned_repeat_routed,
        ):
            pinned_repeat = self.client.post(
                reverse("dismiss_home_item"), {"key": "getting_started_skip_profile"}
            )
        self.assertEqual(pinned_repeat.status_code, 302)
        self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, pinned_repeat.cookies)
        pinned_primary = [
            sql for sql in pinned_repeat_routed.primary if sql.strip().upper() != "BEGIN"
        ]
        self.assertFalse(
            _touches(pinned_primary, 'UPDATE "accounts_user"'), pinned_repeat_routed.describe()
        )

    def test_home_dismiss_postgres_merge_is_atomic_and_folds_lsn(self) -> None:
        from accounts.views.home_dismissals import _persist_home_dismissal

        user = User.objects.create_user(
            username="dismiss-atomic@example.invalid",
            email="dismiss-atomic@example.invalid",
            password="pw-123456789",
            home_dismissals={"getting_started_skip_course": True},
        )
        stale_snapshot: dict[str, object] = {}
        executed: list[tuple[str, list[object]]] = []

        class _FakeCursor:
            def __enter__(self) -> _FakeCursor:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def execute(self, sql: str, params: list[object]) -> None:
                executed.append((sql, list(params)))

            def fetchone(self) -> tuple[str]:
                return ("0/2A",)

        class _FakeConnection:
            ops = connection.ops

            def cursor(self) -> _FakeCursor:
                return _FakeCursor()

        fake_connection = _FakeConnection()
        with (
            mock.patch("accounts.session_store.combined_cycle_write", return_value=True),
            mock.patch("django.db.connections") as mock_connections,
            mock.patch("accounts.session_store._note_primary_autocommit_lsn") as noted,
        ):
            mock_connections.__getitem__.return_value = fake_connection
            _persist_home_dismissal(user, stale_snapshot, "getting_started_skip_profile")

        self.assertEqual(len(executed), 1, executed)
        sql, params = executed[0]
        # Atomic key merge: the stale snapshot is never embedded, so a
        # concurrent key already on the primary survives this UPDATE.
        self.assertIn("||", sql)
        self.assertIn("COALESCE", sql)
        self.assertIn("pg_current_wal_insert_lsn", sql)
        self.assertEqual(params[0], '{"getting_started_skip_profile":true}')
        self.assertNotIn("getting_started_skip_course", str(params[0]))
        self.assertEqual(params[1], user.pk)
        noted.assert_called_once()
        # In-memory copy still reflects the request's own dismissal.
        self.assertEqual(user.home_dismissals, {"getting_started_skip_profile": True})

    def test_home_dismiss_fallback_keeps_single_statement_update(self) -> None:
        from accounts.views.home_dismissals import _persist_home_dismissal

        user = User.objects.create_user(
            username="dismiss-fallback@example.invalid",
            email="dismiss-fallback@example.invalid",
            password="pw-123456789",
            home_dismissals={},
        )
        with CaptureQueriesContext(connection) as captured:
            _persist_home_dismissal(user, {}, "getting_started_skip_profile")

        updates = [sql for sql in _tables(captured) if sql.startswith('UPDATE "accounts_user"')]
        self.assertEqual(len(updates), 1, _tables(captured))
        user.refresh_from_db()
        self.assertEqual(user.home_dismissals, {"getting_started_skip_profile": True})
