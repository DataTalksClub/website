"""Server-side budget for the login/OAuth callback (intake fast-pages, AC3).

The callback's total latency has two parts: this site's own work (session,
provider-app lookup, the verified-email reconciliation in
``ConsolidatingSocialAccountAdapter.pre_social_login``, the social-link
writes and the session login) and the provider round trip (the token
exchange plus the user-info fetch, one to two HTTPS round trips to Google,
GitHub or Slack).

The provider part is network, not code: it is measured from the production
region with curl and documented in the intake report (Google ~45 ms, GitHub
~80 ms, Slack ~190 ms per round trip from the EU; a callback therefore
spends ~100-400 ms outside this site).  What this test pins is the part the
site owns: with the provider stubbed out, the callback through to the
session login completes in a bounded number of indexed single-row
reads/writes -- no per-item fan-out -- comfortably inside the 300 ms
server-side budget.
"""

from __future__ import annotations

from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.providers.oauth2.client import OAuth2Client
from django.contrib.sessions.models import Session
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext

from accounts.auth import (
    ConsolidatingSocialAccountAdapter,
    _flush_other_user_sessions,
    _has_unresolved_email_collision,
)
from accounts.models import User, UserSession
from accounts.tests.test_imported_account_social_matching import (
    SYNTHETIC_ACCESS_TOKEN,
    ImportedAccountSignInTestCase,
    _FakeProviderSession,
)

#: The callback's own work stays far below this.  Measured at 24 queries for
#: a launch-day link of an imported member (session + app lookups, the
#: verified-email candidate resolution, identity activation, the social-link
#: and audit writes, the session login) and 14 for a returning sign-in with
#: stable provider data; the headroom covers small bounded additions, while
#: any per-row fan-out would exceed it by an order of magnitude.
CALLBACK_QUERY_BUDGET = 30


class OAuthCallbackBudgetTests(ImportedAccountSignInTestCase):
    def test_google_callback_completes_its_own_work_within_budget(self) -> None:
        user = self.imported_user(email="callback.budget@example.invalid")
        client: Client = Client()
        start = client.post("/accounts/google/login/")
        self.assertEqual(start.status_code, 302)
        state = parse_qs(urlsplit(start.headers["Location"]).query)["state"][0]
        routes = self.google_routes(
            uid="google-uid-callback-budget",
            email="callback.budget@example.invalid",
        )

        def fake_session(_self: object) -> _FakeProviderSession:
            return _FakeProviderSession(routes)

        def fake_access_token(
            _self: object, code: object, pkce_code_verifier: object = None
        ) -> dict[str, str]:
            del code, pkce_code_verifier
            return {"access_token": SYNTHETIC_ACCESS_TOKEN}

        with (
            patch.object(
                ConsolidatingSocialAccountAdapter,
                "get_requests_session",
                fake_session,
            ),
            patch.object(OAuth2Client, "get_access_token", fake_access_token),
            CaptureQueriesContext(connection) as captured,
        ):
            response = client.get(
                "/accounts/google/login/callback/",
                {"code": "synthetic-code", "state": state},
                follow=False,
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/")
        self.assertEqual(int(client.session["_auth_user_id"]), user.pk)
        self.assertLessEqual(len(captured), CALLBACK_QUERY_BUDGET)

    def test_first_social_link_flushes_without_scanning_django_session(self) -> None:
        user = self.imported_user(email="github.multi@example.invalid")
        existing_client = Client()
        existing_client.force_login(user)
        existing_key = existing_client.session.session_key

        client = Client()
        start = client.post("/accounts/github/login/")
        self.assertEqual(start.status_code, 302)
        state = parse_qs(urlsplit(start.headers["Location"]).query)["state"][0]
        routes = self.github_routes(
            uid="github-uid-multi-email",
            profile_email="github.multi@example.invalid",
            emails=(
                ("alt1@example.invalid", True, False),
                ("alt2@example.invalid", True, False),
                ("alt3@example.invalid", True, False),
                ("github.multi@example.invalid", True, True),
            ),
        )

        def fake_session(_self: object) -> _FakeProviderSession:
            return _FakeProviderSession(routes)

        def fake_access_token(
            _self: object, code: object, pkce_code_verifier: object = None
        ) -> dict[str, str]:
            del code, pkce_code_verifier
            return {"access_token": SYNTHETIC_ACCESS_TOKEN}

        with (
            patch.object(
                ConsolidatingSocialAccountAdapter,
                "get_requests_session",
                fake_session,
            ),
            patch.object(OAuth2Client, "get_access_token", fake_access_token),
            CaptureQueriesContext(connection) as captured,
        ):
            response = client.get(
                "/accounts/github/login/callback/",
                {"code": "synthetic-code", "state": state},
                follow=False,
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(int(client.session["_auth_user_id"]), user.pk)
        self.assertFalse(Session.objects.filter(session_key=existing_key).exists())
        full_session_scans = [
            q["sql"]
            for q in captured
            if "django_session" in q["sql"].lower()
            and "expire_date" in q["sql"].lower()
            and "session_key" not in q["sql"].lower().split("where", 1)[-1]
        ]
        self.assertEqual(full_session_scans, [])

    def test_provider_requests_session_is_pooled_and_clears_state_on_exit(self) -> None:
        adapter = ConsolidatingSocialAccountAdapter()
        with adapter.get_requests_session() as first:
            first.cookies.set("leaked", "value")
            first.auth = ("user", "secret")
        with adapter.get_requests_session() as second:
            self.assertIs(first, second)
            self.assertEqual(len(second.cookies), 0)
            self.assertIsNone(second.auth)

    def _callback_with_capture(self, *, provider: str, routes: dict[str, object]):
        client: Client = Client()
        start = client.post(f"/accounts/{provider}/login/")
        self.assertEqual(start.status_code, 302)
        state = parse_qs(urlsplit(start.headers["Location"]).query)["state"][0]

        def fake_session(_self: object) -> _FakeProviderSession:
            return _FakeProviderSession(routes)

        def fake_access_token(
            _self: object, code: object, pkce_code_verifier: object = None
        ) -> dict[str, str]:
            del code, pkce_code_verifier
            return {"access_token": SYNTHETIC_ACCESS_TOKEN}

        with (
            patch.object(
                ConsolidatingSocialAccountAdapter,
                "get_requests_session",
                fake_session,
            ),
            patch.object(OAuth2Client, "get_access_token", fake_access_token),
            CaptureQueriesContext(connection) as captured,
        ):
            response = client.get(
                f"/accounts/{provider}/login/callback/",
                {"code": "synthetic-code", "state": state},
                follow=False,
            )
        return client, response, captured

    def test_returning_google_with_stable_extra_data_skips_social_account_update(
        self,
    ) -> None:
        """A returning sign-in whose provider data is unchanged writes no row.

        The lookup, the uid-conflict probe and the session login are the whole
        callback; the social-account ``UPDATE`` (the callback's first primary
        write, which pins every later read to the primary) runs only when the
        stable provider data actually changed.
        """

        user = self.imported_user(email="stable.returning@example.invalid")
        first_client, first_response, _ = self._callback_with_capture(
            provider="google",
            routes=self.google_routes(
                uid="google-uid-stable",
                email="stable.returning@example.invalid",
            ),
        )
        self.assertEqual(first_response.status_code, 302)
        self.assertEqual(int(first_client.session["_auth_user_id"]), user.pk)
        stored = SocialAccount.objects.get(provider="google", uid="google-uid-stable")

        second_client, second_response, captured = self._callback_with_capture(
            provider="google",
            routes=self.google_routes(
                uid="google-uid-stable",
                email="stable.returning@example.invalid",
            ),
        )
        self.assertEqual(second_response.status_code, 302)
        self.assertEqual(int(second_client.session["_auth_user_id"]), user.pk)
        updates = [
            q["sql"]
            for q in captured
            if q["sql"].lstrip().upper().startswith("UPDATE")
            and "socialaccount_socialaccount" in q["sql"].lower()
        ]
        self.assertEqual(updates, [])
        self.assertEqual(SocialAccount.objects.filter(user=user).count(), 1)
        self.assertEqual(stored.pk, SocialAccount.objects.get(user=user).pk)
        # Returning lookup annotates sibling provider-uid conflict in the same
        # SELECT instead of issuing a second query against socialaccount_socialaccount.
        social_selects = [
            q["sql"]
            for q in captured
            if q["sql"].lstrip().upper().startswith("SELECT")
            and 'FROM "socialaccount_socialaccount"' in q["sql"]
        ]
        self.assertEqual(len(social_selects), 1, social_selects)

    def test_returning_google_conflict_detected_from_annotated_lookup(self) -> None:
        user = self.imported_user(email="conflict.returning@example.invalid")
        SocialAccount.objects.create(user=user, provider="google", uid="google-uid-primary")
        SocialAccount.objects.create(user=user, provider="google", uid="google-uid-sibling")

        client, response, captured = self._callback_with_capture(
            provider="google",
            routes=self.google_routes(
                uid="google-uid-primary",
                email="conflict.returning@example.invalid",
            ),
        )
        self.assertEqual(response.status_code, 409)
        self.assertNotIn("_auth_user_id", client.session)
        social_selects = [
            q["sql"]
            for q in captured
            if q["sql"].lstrip().upper().startswith("SELECT")
            and 'FROM "socialaccount_socialaccount"' in q["sql"]
        ]
        self.assertEqual(len(social_selects), 1, social_selects)

    def test_github_volatile_counts_do_not_rewrite_the_social_account(self) -> None:
        """Follower/repo counts move without the member; they must not rewrite.

        GitHub's profile carries counts and timestamps that change between
        sign-ins on their own.  Treating them as identity rewrote the stored
        row (and its ``last_login``) on nearly every GitHub callback.
        """

        user = self.imported_user(email="volatile.github@example.invalid")
        first_client, first_response, _ = self._callback_with_capture(
            provider="github",
            routes=self.github_routes(
                uid="github-uid-volatile",
                profile_email="volatile.github@example.invalid",
                emails=(("volatile.github@example.invalid", True, True),),
            ),
        )
        self.assertEqual(first_response.status_code, 302)
        account = SocialAccount.objects.get(provider="github", uid="github-uid-volatile")
        # Simulate GitHub moving its volatile fields between sign-ins.
        account.extra_data = {
            **account.extra_data,
            "followers": 41,
            "following": 7,
            "public_repos": 12,
            "updated_at": "2026-12-12T00:00:00Z",
        }
        account.save(update_fields=["extra_data"])
        before_last_login = SocialAccount.objects.get(pk=account.pk).last_login

        second_client, second_response, captured = self._callback_with_capture(
            provider="github",
            routes=self.github_routes(
                uid="github-uid-volatile",
                profile_email="volatile.github@example.invalid",
                emails=(("volatile.github@example.invalid", True, True),),
            ),
        )
        self.assertEqual(second_response.status_code, 302)
        self.assertEqual(int(second_client.session["_auth_user_id"]), user.pk)
        updates = [
            q["sql"]
            for q in captured
            if q["sql"].lstrip().upper().startswith("UPDATE")
            and "socialaccount_socialaccount" in q["sql"].lower()
        ]
        self.assertEqual(updates, [])
        self.assertEqual(SocialAccount.objects.get(pk=account.pk).last_login, before_last_login)

    def test_email_collision_check_is_a_single_indexed_probe(self) -> None:
        """The activation guard costs one round trip, empty or not."""

        member = self.imported_user(email="collision.probe@example.invalid")
        with CaptureQueriesContext(connection) as captured:
            collided = _has_unresolved_email_collision(
                email="collision.probe@example.invalid",
                user_id=member.pk,
            )
        self.assertFalse(collided)
        statements = [
            q["sql"]
            for q in captured
            if not q["sql"].lstrip().upper().startswith(("SAVEPOINT", "RELEASE"))
        ]
        self.assertEqual(len(statements), 1, statements)

    def test_oauth_signup_skips_unindexed_accounts_user_email_scan(self) -> None:
        _, response, captured = self._callback_with_capture(
            provider="github",
            routes=self.github_routes(
                uid="github-uid-signup-no-seqscan",
                profile_email="signup.noseq@example.invalid",
                emails=(("signup.noseq@example.invalid", True, True),),
            ),
        )
        self.assertEqual(response.status_code, 302)
        unindexed_user_email_selects = [
            q["sql"]
            for q in captured
            if '"accounts_user"."email" =' in q["sql"]
            and q["sql"].lstrip().upper().startswith("SELECT")
        ]
        self.assertEqual(unindexed_user_email_selects, [])

    def test_first_link_annotates_provider_uid_conflict_on_candidate_lookup(self) -> None:
        user = self.imported_user(email="firstlink.conflict@example.invalid")
        client, response, captured = self._callback_with_capture(
            provider="github",
            routes=self.github_routes(
                uid="github-uid-firstlink-annot",
                profile_email="firstlink.conflict@example.invalid",
                emails=(("firstlink.conflict@example.invalid", True, True),),
            ),
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(int(client.session["_auth_user_id"]), user.pk)
        standalone_conflict_selects = [
            q["sql"]
            for q in captured
            if '"socialaccount_socialaccount"."provider"' in q["sql"]
            and '"socialaccount_socialaccount"."user_id"' in q["sql"]
            and "NOT" in q["sql"]
            and "EXISTS" not in q["sql"]
        ]
        self.assertEqual(standalone_conflict_selects, [])

    def test_keepwarm_interval_stays_under_typical_60s_idle_timeout(self) -> None:
        from accounts.auth import PROVIDER_KEEPWARM_INTERVAL

        low, high = PROVIDER_KEEPWARM_INTERVAL
        self.assertGreater(low, 0.0)
        self.assertLess(high, 60.0)


class UserSessionTrackingTests(TestCase):
    def test_login_records_user_session_and_logout_removes_it(self) -> None:
        user = User.objects.create_user(
            username="session-track-user",
            email="session.track@example.invalid",
            password="synthetic-password",
        )
        client = Client()
        self.assertTrue(client.login(username="session-track-user", password="synthetic-password"))
        session_key = client.session.session_key
        self.assertIsNotNone(session_key)
        self.assertTrue(UserSession.objects.filter(user=user, session_key=session_key).exists())

        client.logout()
        self.assertFalse(UserSession.objects.filter(session_key=session_key).exists())

    def test_flush_other_user_sessions_never_scans_django_session(self) -> None:
        target = User.objects.create_user(
            username="flush-target",
            email="flush.target@example.invalid",
            password="synthetic-password",
        )
        other = User.objects.create_user(
            username="flush-other",
            email="flush.other@example.invalid",
            password="synthetic-password",
        )

        stale_client_1 = Client()
        stale_client_1.force_login(target)
        stale_key_1 = stale_client_1.session.session_key

        stale_client_2 = Client()
        stale_client_2.force_login(target)
        stale_key_2 = stale_client_2.session.session_key

        current_client = Client()
        current_client.force_login(target)
        current_key = current_client.session.session_key

        other_client = Client()
        other_client.force_login(other)
        other_key = other_client.session.session_key

        class _StubRequest:
            session = current_client.session

        with CaptureQueriesContext(connection) as captured:
            _flush_other_user_sessions(_StubRequest(), target)

        unscoped_django_session_selects = [
            q["sql"]
            for q in captured
            if "django_session" in q["sql"].lower()
            and q["sql"].lstrip().upper().startswith("SELECT")
            and "session_key" not in q["sql"].lower().split("where", 1)[-1]
        ]
        self.assertEqual(unscoped_django_session_selects, [])
        self.assertFalse(Session.objects.filter(session_key=stale_key_1).exists())
        self.assertFalse(Session.objects.filter(session_key=stale_key_2).exists())
        self.assertFalse(UserSession.objects.filter(session_key=stale_key_1).exists())
        self.assertFalse(UserSession.objects.filter(session_key=stale_key_2).exists())
        self.assertTrue(Session.objects.filter(session_key=current_key).exists())
        self.assertTrue(UserSession.objects.filter(session_key=current_key).exists())
        self.assertTrue(Session.objects.filter(session_key=other_key).exists())
        self.assertTrue(UserSession.objects.filter(session_key=other_key).exists())
