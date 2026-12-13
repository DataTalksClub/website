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
* the password check comes first, so a social-only account answers without
  any query;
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
    def test_passwordless_account_answers_without_any_query(self) -> None:
        user = User.objects.create_user(
            username="social-check@example.invalid", email="social-check@example.invalid"
        )
        user.set_unusable_password()
        user.save()

        with CaptureQueriesContext(connection) as captured:
            confirmed = email_signup_already_confirmed(user)

        self.assertFalse(confirmed)
        self.assertEqual(captured.captured_queries, [])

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
