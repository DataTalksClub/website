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

import json
from typing import cast
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.providers.oauth2.client import OAuth2Client
from django.contrib.sessions.models import Session
from django.db import connection
from django.test import Client, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext

from accounts.auth import (
    ConsolidatingSocialAccountAdapter,
    _flush_other_user_sessions,
    _has_unresolved_email_collision,
)
from accounts.models import User, UserSession
from accounts.session_store import combined_cycle_write
from accounts.tests.test_imported_account_social_matching import (
    SYNTHETIC_ACCESS_TOKEN,
    ImportedAccountSignInTestCase,
    _FakeProviderSession,
)
from test_support.cache_calls import count_cache_calls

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

    def test_signed_in_github_connect_preserves_first_link(self) -> None:
        email = "connect@example.invalid"
        user = self.imported_user(email=email)
        uid = "github-connect"
        client, response, captured = self._callback_with_capture(
            provider="github",
            routes=self.github_routes(uid=uid, profile_email=email, emails=((email, True, True),)),
            connect_user=user,
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(int(client.session["_auth_user_id"]), user.pk)
        account = SocialAccount.objects.get(provider="github", uid=uid)
        self.assertEqual(account.user_id, user.pk)
        self.assertIsNotNone(account.date_joined)
        self.assertFalse(
            any(
                query["sql"].lstrip().upper().startswith('UPDATE "SOCIALACCOUNT_SOCIALACCOUNT"')
                for query in captured
            )
        )

    def _callback_with_capture(
        self, *, provider: str, routes: dict[str, object], connect_user: User | None = None
    ):
        client: Client = Client()
        url = f"/accounts/{provider}/login/"
        if connect_user is not None:
            client.force_login(connect_user)
            url += "?process=connect"
        start = client.post(url)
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


class FirstLinkSlowBranchBudgetTests(OAuthCallbackBudgetTests):
    """Slow branch (first link) budgets: prod <= 6 total SQL, <= 2-3 primary, <= 2 cache.

    The slow branch is a first link of an imported (linkless) member.  On
    PostgreSQL the activation is one autocommitted CTE (Identity + User +
    SocialAccount) and the session cycle is one more (new session, old row,
    UserSession mapping, ``last_login``, the link-succeeded audit and the
    other-session revocation): two primary statements plus the WAL LSN read,
    with the candidate lookup (one UNION-subquery statement), the social
    miss and the session read on the standby -- six in all.  SQLite has no
    data-modifying CTEs, so it runs the sequential fallbacks (a transaction
    with three activation writes, then the insert/delete/mapping, the audit
    and the ``last_login`` in turn); the bounds below are the prod targets
    plus those known extras.  What holds on both databases, and is what
    delivers the prod budget, is structural: one candidate query, no
    collision probe (skipped for a single candidate; the race still fails
    closed through the CAS WHERE clauses and the conditional unique
    constraint), at most one stale-session read, and at most two cache ops.
    """

    #: SQLite-adjusted bounds (warm process caches, savepoints excluded).
    #: Measured warm: 13 total, 1 cache op.  The same callback on
    #: PostgreSQL is 6 total SQL (candidate, social miss and session reads
    #: on the standby; one activation CTE and one session-cycle CTE on the
    #: primary) with the same cache count; the headroom below covers small
    #: bounded additions, while any re-added per-link query fan-out exceeds
    #: it.
    SLOW_BRANCH_TOTAL = 16
    SLOW_BRANCH_CACHE = 2
    #: PostgreSQL prod budget (<= 6 total SQL incl. the LSN read; measured 5
    #: captured + 1, with exactly 2 primary write statements).
    PG_TOTAL = 4
    PG_PRIMARY_WRITES = 2

    def test_first_link_stays_within_the_slow_branch_budget(self) -> None:
        # Warm the per-process caches (provider app, settings) the way any
        # earlier request in the process would: the measured callback is the
        # steady state, not a cold boot.
        warm_user = self.imported_user(email="slow.warm@example.invalid")
        warm_client, warm_response, _ = self._callback_with_capture(
            provider="google",
            routes=self.google_routes(
                uid="google-uid-slow-warm", email="slow.warm@example.invalid"
            ),
        )
        self.assertEqual(warm_response.status_code, 302)
        self.assertEqual(int(warm_client.session["_auth_user_id"]), warm_user.pk)

        user = self.imported_user(email="slow.branch@example.invalid")
        client: Client = Client()
        start = client.post("/accounts/google/login/")
        self.assertEqual(start.status_code, 302)
        state = parse_qs(urlsplit(start.headers["Location"]).query)["state"][0]
        routes = self.google_routes(
            uid="google-uid-slow-branch", email="slow.branch@example.invalid"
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
            patch(
                "accounts.auth._has_unresolved_email_collision",
                side_effect=AssertionError("collision probe must stay skipped"),
            ),
            CaptureQueriesContext(connection) as captured,
            count_cache_calls() as cache_calls,
        ):
            response = client.get(
                "/accounts/google/login/callback/",
                {"code": "synthetic-code", "state": state},
                follow=False,
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(int(client.session["_auth_user_id"]), user.pk)
        statements = [
            q["sql"]
            for q in captured
            if not q["sql"].lstrip().upper().startswith(("SAVEPOINT", "RELEASE"))
        ]
        self.assertLessEqual(len(statements), self.SLOW_BRANCH_TOTAL, statements)
        self.assertLessEqual(cache_calls.total, self.SLOW_BRANCH_CACHE, repr(cache_calls))
        if combined_cycle_write("default"):
            # The production budget, pinned where it is attainable: <= 6
            # total SQL and at most 2 primary writes (the activation CTE and
            # the session-cycle CTE; the WAL LSN read is not a write).
            self.assertLessEqual(len(statements), self.PG_TOTAL, statements)
            writes = [
                sql
                for sql in statements
                if not sql.lstrip("( ").upper().startswith(("SELECT", "BEGIN", "COMMIT"))
            ]
            self.assertLessEqual(len(writes), self.PG_PRIMARY_WRITES, writes)
        # One combined standby statement (SocialAccount + candidate UNION as a
        # pk subquery plus per-address and conflict EXISTS probes) instead of a
        # separate SocialAccount miss followed by a candidate fetch.
        user_selects = [
            sql
            for sql in statements
            if sql.lstrip().upper().startswith("SELECT") and '"accounts_user"' in sql
        ]
        self.assertEqual(len(user_selects), 1, statements)
        self.assertEqual(sum(1 for sql in user_selects if "UNION ALL" in sql), 1, statements)
        # At most one stale-session read (the SQLite fallback's; the
        # PostgreSQL fast path revokes by user id in the session CTE with
        # none).  The SQLite mapping check (`session_key =` for the new key,
        # in the CTE on PostgreSQL) is the only other UserSession read.
        stale_reads = [
            sql
            for sql in statements
            if sql.lstrip().upper().startswith("SELECT")
            and '("accounts_usersession"."user_id" =' in sql
        ]
        self.assertLessEqual(len(stale_reads), 1, statements)
        # The link landed: active identity, social account, last login.
        user.refresh_from_db()
        self.assertIsNotNone(user.last_login)
        self.assertEqual(
            SocialAccount.objects.get(provider="google", uid="google-uid-slow-branch").user_id,
            user.pk,
        )
        # The deferred link-succeeded trail landed in the same session-cycle
        # write (its own INSERT on SQLite, a clause of the CTE on
        # PostgreSQL), redacted like ``record_audit_event``.
        from core.models import AuditEvent

        audit = AuditEvent.objects.get(action="accounts.identity.link_succeeded", actor_id=user.pk)
        self.assertEqual(audit.outcome, "succeeded")
        rendered_audit = json.dumps(audit.metadata, sort_keys=True)
        self.assertNotIn("slow.branch@example.invalid", rendered_audit)


class NewUserSignupBudgetTests(ImportedAccountSignInTestCase):
    """Brand-new provider sign-up (``auth.user_created``): the ~75% callback.

    On PostgreSQL the whole callback is five statements: the session read and
    the social-account miss and the candidate/claim lookup on the standby,
    then one signup CTE (user, identity row, social account, addresses) and
    one session-cycle CTE on the primary -- no username probe, no separate
    claimed-address probe, and no cache traffic (no ``post_save`` fan-out for
    an account that cannot have cached state).
    """

    PG_TOTAL = 5
    PG_PRIMARY_WRITES = 2
    SQLITE_TOTAL = 16

    def _callback_with_capture(self, *, provider: str, routes: dict[str, object]):
        return OAuthCallbackBudgetTests._callback_with_capture(
            cast(OAuthCallbackBudgetTests, self), provider=provider, routes=routes
        )

    def _statements(self, captured) -> list[str]:
        return [
            q["sql"]
            for q in captured
            if not q["sql"].lstrip().upper().startswith(("SAVEPOINT", "RELEASE"))
        ]

    def _signup(self, provider: str, routes: dict[str, object]):
        # Warm the per-process caches the way an earlier request would.
        self._callback_with_capture(
            provider="google",
            routes=self.google_routes(uid="newuser-warm", email="newuser.warm@example.invalid"),
        )
        with count_cache_calls() as cache_calls:
            client, response, captured = self._callback_with_capture(
                provider=provider, routes=routes
            )
        return client, response, captured, cache_calls

    def _assert_budget(self, captured, cache_calls) -> None:
        statements = self._statements(captured)
        if combined_cycle_write("default"):
            self.assertEqual(cache_calls.total, 0, repr(cache_calls))
            self.assertLessEqual(len(statements), self.PG_TOTAL, statements)
            writes = [
                sql
                for sql in statements
                if not sql.lstrip("( ").upper().startswith(("SELECT", "BEGIN", "COMMIT"))
            ]
            self.assertEqual(len(writes), self.PG_PRIMARY_WRITES, writes)
            self.assertTrue(writes[0].lstrip().upper().startswith("WITH U_ROW"), writes[0])
            # Neither the username probe nor the standalone claim probe runs.
            self.assertEqual(
                [
                    s
                    for s in statements
                    if 'FROM "accounts_user" WHERE "accounts_user"."username"' in s
                ],
                [],
            )
            self.assertEqual(
                [
                    s
                    for s in statements
                    if s.lstrip().upper().startswith("SELECT 1 AS")
                    and "UPPER(U0" in s
                    and "LIMIT 1) OR EXISTS" in s
                ],
                [],
            )
        else:
            # The stock ORM path keeps its ``post_save`` cache traffic.
            self.assertLessEqual(cache_calls.total, 2, repr(cache_calls))
            self.assertLessEqual(len(statements), self.SQLITE_TOTAL, statements)

    def test_google_new_user_signup_stays_within_budget(self) -> None:
        client, response, captured, cache_calls = self._signup(
            "google",
            self.google_routes(uid="newuser-google", email="new.google@example.invalid"),
        )
        self.assertEqual(response.status_code, 302)
        user = User.objects.get(email="new.google@example.invalid")
        self.assertEqual(int(client.session["_auth_user_id"]), user.pk)
        self._assert_budget(captured, cache_calls)

    def test_github_ready_verified_address_shares_the_uid_probe(self) -> None:
        from accounts.tests.test_github_oauth import _inline_concurrency

        with _inline_concurrency():
            client, response, captured, cache_calls = self._signup(
                "github",
                self.github_routes(
                    uid="github-ready",
                    profile_email=None,
                    emails=(("ready@example.invalid", True, True),),
                ),
            )
        self.assertEqual(response.status_code, 302)
        user = User.objects.get(email="ready@example.invalid")
        self.assertEqual(int(client.session["_auth_user_id"]), user.pk)
        self._assert_budget(captured, cache_calls)
        probes = [
            sql
            for sql in self._statements(captured)
            if sql.lstrip().upper().startswith("SELECT")
            and (
                'FROM "socialaccount_socialaccount"' in sql
                or 'FROM "accounts_ext_identitystate"' in sql
            )
        ]
        self.assertEqual(len(probes), 1)
        self.assertIn('FROM "accounts_ext_identitystate"', probes[0])
        self.assertIn('FROM "socialaccount_socialaccount"', probes[0])
        if combined_cycle_write("default"):
            self.assertLessEqual(len(self._statements(captured)), 4)

    def test_github_new_user_signup_stays_within_budget(self) -> None:
        client, response, captured, cache_calls = self._signup(
            "github",
            self.github_routes(
                uid="newuser-github",
                profile_email="new.github@example.invalid",
                emails=(
                    ("new.github@example.invalid", True, True),
                    ("new.github.second@example.invalid", True, False),
                ),
            ),
        )
        self.assertEqual(response.status_code, 302)
        user = User.objects.get(email="new.github@example.invalid")
        self.assertEqual(int(client.session["_auth_user_id"]), user.pk)
        self._assert_budget(captured, cache_calls)
        addresses = {
            a.email: (a.verified, a.primary) for a in EmailAddress.objects.filter(user=user)
        }
        self.assertEqual(addresses["new.github@example.invalid"], (True, True))
        self.assertEqual(sum(1 for _v, primary in addresses.values() if primary), 1)

    def test_new_user_rows_and_event_are_complete(self) -> None:
        with patch("accounts.signals.record_event") as record:
            client, response, _captured, _cache = self._signup(
                "google",
                self.google_routes(uid="newuser-rows", email="new.rows@example.invalid"),
            )
        self.assertEqual(response.status_code, 302)
        user = User.objects.get(email="new.rows@example.invalid")
        self.assertEqual(int(client.session["_auth_user_id"]), user.pk)
        self.assertFalse(user.has_usable_password())
        self.assertRegex(user.username, r"^[a-z0-9]{8}$")
        self.assertIsNotNone(user.last_login)
        self.assertEqual(user.identity.normalized_email, "new.rows@example.invalid")
        account = SocialAccount.objects.get(provider="google", uid="newuser-rows")
        self.assertEqual(account.user_id, user.pk)
        address = EmailAddress.objects.get(user=user)
        self.assertEqual(
            (address.email, address.verified, address.primary),
            ("new.rows@example.invalid", True, True),
        )
        self.assertTrue(UserSession.objects.filter(user=user).exists())
        created = [
            c
            for c in record.call_args_list
            if c.args[:1] == ("auth.user_created",) and c.kwargs["user"].pk == user.pk
        ]
        self.assertEqual(len(created), 1, record.call_args_list)

    def test_unverified_address_of_another_account_still_denies_signup(self) -> None:
        other = User.objects.create_user(
            username="claims-unverified",
            email="elsewhere.claims@example.invalid",
            password="synthetic-password",
        )
        EmailAddress.objects.create(
            user=other, email="new.claimed@example.invalid", verified=False, primary=False
        )
        before = User.objects.count()
        client, response, _captured = self._callback_with_capture(
            provider="google",
            routes=self.google_routes(uid="newuser-claimed", email="new.claimed@example.invalid"),
        )
        self.assertNotIn("_auth_user_id", client.session)
        self.assertEqual(User.objects.count(), before)
        self.assertFalse(SocialAccount.objects.filter(uid="newuser-claimed").exists())
        del response

    def test_username_collision_is_retried_once(self) -> None:
        from django.utils import crypto

        real = crypto.get_random_string
        User.objects.create_user(
            username="aaaaaaaa", email="taken.name@example.invalid", password="synthetic-password"
        )
        names = iter(["aaaaaaaa", "bbbbbbbb"])

        def fake(length, allowed_chars=None):
            if length == 8:
                return next(names, real(length, allowed_chars))
            return real(length, allowed_chars)

        with patch.object(crypto, "get_random_string", fake):
            client, response, _captured = self._callback_with_capture(
                provider="google",
                routes=self.google_routes(
                    uid="newuser-collide", email="new.collide@example.invalid"
                ),
            )
        self.assertEqual(response.status_code, 302)
        user = User.objects.get(email="new.collide@example.invalid")
        if combined_cycle_write("default"):
            self.assertEqual(user.username, "bbbbbbbb")
        self.assertEqual(int(client.session["_auth_user_id"]), user.pk)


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


def _encode_jwt_segment(payload: object) -> str:
    import base64

    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _synthetic_google_id_token(claims: dict[str, object]) -> str:
    header = _encode_jwt_segment({"alg": "RS256", "kid": "synthetic-kid", "typ": "JWT"})
    body = _encode_jwt_segment(claims)
    return f"{header}.{body}.synthetic-signature"


class GoogleDirectTlsCallbackAndCacheBudgetTests(ImportedAccountSignInTestCase):
    """Regression coverage for direct-TLS Google callbacks, SocialApp cache, and TLS reuse."""

    def setUp(self) -> None:
        from django.core.cache import cache

        from course_management.observability.events import event_schema_version

        super().setUp()
        cache.clear()
        event_schema_version()

    def _base_claims(
        self,
        *,
        uid: str,
        email: str,
        email_verified: bool = True,
        now: int | None = None,
    ) -> dict[str, object]:
        import time

        ts = int(time.time()) if now is None else now
        return {
            "iss": "https://accounts.google.com",
            "aud": "synthetic-google-client-id",
            "sub": uid,
            "email": email,
            "email_verified": email_verified,
            "name": "Synthetic Member",
            "given_name": "Synthetic",
            "family_name": "Member",
            "picture": "https://lh3.googleusercontent.com/a/synthetic",
            "iat": ts - 5,
            "exp": ts + 300,
        }

    def _run_direct_tls_google_callback(self, id_token: str):
        client = Client()
        start = client.post("/accounts/google/login/")
        self.assertEqual(start.status_code, 302)
        state = parse_qs(urlsplit(start.headers["Location"]).query)["state"][0]

        def fake_no_http_session(_self: object) -> _FakeProviderSession:
            # Empty route table: any accidental /oauth2/v2/userinfo or JWKS fetch fails 404.
            return _FakeProviderSession({})

        def fake_access_token(
            _self: object, code: object, pkce_code_verifier: object = None
        ) -> dict[str, str]:
            del code, pkce_code_verifier
            return {
                "access_token": SYNTHETIC_ACCESS_TOKEN,
                "token_type": "Bearer",
                "id_token": id_token,
            }

        with (
            patch.object(
                ConsolidatingSocialAccountAdapter,
                "get_requests_session",
                fake_no_http_session,
            ),
            patch.object(OAuth2Client, "get_access_token", fake_access_token),
        ):
            response = client.get(
                "/accounts/google/login/callback/",
                {"code": "synthetic-code", "state": state},
                follow=False,
            )
        return client, response

    def test_direct_tls_id_token_rejects_invalid_claims_and_jti_replay(self) -> None:
        import time

        now = int(time.time())
        valid = self._base_claims(
            uid="direct-tls-invalid", email="direct.invalid@example.invalid", now=now
        )
        bad_tokens = [
            ("wrong_iss", _synthetic_google_id_token({**valid, "iss": "https://evil.example"})),
            ("wrong_aud", _synthetic_google_id_token({**valid, "aud": "wrong-client-id"})),
            ("expired", _synthetic_google_id_token({**valid, "exp": now - 1})),
            (
                "missing_exp",
                _synthetic_google_id_token({k: v for k, v in valid.items() if k != "exp"}),
            ),
            ("bool_exp", _synthetic_google_id_token({**valid, "exp": True})),
            ("future_nbf", _synthetic_google_id_token({**valid, "nbf": now + 60})),
            ("future_iat", _synthetic_google_id_token({**valid, "iat": now + 60})),
            ("non_str_sub", _synthetic_google_id_token({**valid, "sub": 12345})),
            ("malformed_segments", "not-a-jwt"),
            ("bad_base64", "!!!.@@@.###"),
        ]
        for label, bad_token in bad_tokens:
            with self.subTest(case=label):
                client, response = self._run_direct_tls_google_callback(bad_token)
                self.assertNotEqual(response.status_code, 302)
                self.assertNotIn("_auth_user_id", client.session)
                self.assertFalse(
                    User.objects.filter(email="direct.invalid@example.invalid").exists()
                )

        # JTI replay enforcement: first use succeeds, second use of same jti is rejected.
        jti_token = _synthetic_google_id_token(
            {
                **self._base_claims(
                    uid="direct-tls-jti", email="direct.jti@example.invalid", now=now
                ),
                "jti": "unique-google-jti-1",
            }
        )
        first_client, first_resp = self._run_direct_tls_google_callback(jti_token)
        self.assertEqual(first_resp.status_code, 302)
        self.assertIn("_auth_user_id", first_client.session)

        replay_client, replay_resp = self._run_direct_tls_google_callback(jti_token)
        self.assertNotEqual(replay_resp.status_code, 302)
        self.assertNotIn("_auth_user_id", replay_client.session)

    def test_non_direct_tls_google_adapter_still_verifies_jwt_signature(self) -> None:
        from allauth.socialaccount.models import SocialApp
        from django.http import HttpRequest

        from accounts.auth import FastGoogleOAuth2Adapter

        adapter = FastGoogleOAuth2Adapter(HttpRequest())
        adapter.did_fetch_access_token = False
        app = SocialApp.objects.get(provider="google")
        token = _synthetic_google_id_token(
            self._base_claims(uid="non-direct-uid", email="nondirect@example.invalid")
        )
        with patch(
            "accounts.auth.google_views._verify_and_decode",
            return_value={"sub": "non-direct-uid"},
        ) as verify_mock:
            decoded = adapter._decode_id_token(app, token)
        self.assertEqual(decoded, {"sub": "non-direct-uid"})
        verify_mock.assert_called_once_with(app, token, verify_signature=True)

    def test_shared_provider_adapter_reuses_preloaded_ssl_context(self) -> None:
        import ssl

        from accounts.auth import (
            _ProviderHTTPAdapter,
            _shared_provider_adapter,
            _shared_provider_ssl_context,
        )

        adapter = _shared_provider_adapter()
        self.assertIsInstance(adapter, _ProviderHTTPAdapter)
        ctx = _shared_provider_ssl_context()
        self.assertIsInstance(ctx, ssl.SSLContext)
        self.assertIs(adapter.poolmanager.connection_pool_kw.get("ssl_context"), ctx)

        class _StubConn:
            cert_reqs: object = None
            ca_certs: object = "sentinel"
            ca_cert_dir: object = "sentinel"

        conn = _StubConn()
        adapter.cert_verify(conn, "https://oauth2.googleapis.com/token", verify=True, cert=None)
        self.assertEqual(conn.cert_reqs, "CERT_REQUIRED")
        self.assertIsNone(conn.ca_certs)
        self.assertIsNone(conn.ca_cert_dir)

        insecure_conn = _StubConn()
        adapter.cert_verify(
            insecure_conn, "https://oauth2.googleapis.com/token", verify=False, cert=None
        )
        self.assertEqual(insecure_conn.cert_reqs, "CERT_NONE")


class SocialAppStandbyCacheTests(TransactionTestCase):
    """Autocommit routing tests: standby SocialApp cache and direct-TLS Google SQL/dbp budgets."""

    def _base_claims(self, *, uid: str, email: str) -> dict[str, object]:
        import time

        ts = int(time.time())
        return {
            "iss": "https://accounts.google.com",
            "aud": "synthetic-google-client-id",
            "sub": uid,
            "email": email,
            "email_verified": True,
            "name": "Synthetic Member",
            "given_name": "Synthetic",
            "family_name": "Member",
            "picture": "https://lh3.googleusercontent.com/a/synthetic",
            "iat": ts - 5,
            "exp": ts + 300,
        }

    def _seed_google_app(self):
        from allauth.socialaccount.models import SocialApp
        from django.conf import settings
        from django.contrib.sites.models import Site
        from django.core.cache import cache

        from course_management.observability.events import event_schema_version

        cache.clear()
        event_schema_version()
        site, _ = Site.objects.get_or_create(
            pk=settings.SITE_ID,
            defaults={"domain": "testserver", "name": "testserver"},
        )
        created = SocialApp.objects.create(
            provider="google",
            name="Google",
            client_id="synthetic-google-client-id",
            secret="synthetic-not-a-secret",
        )
        created.sites.add(site)
        return site, created

    def _run_direct_tls_google_callback(self, id_token: str):
        from contextlib import ExitStack

        from accounts.tests.test_signin_phases import routed_statements

        client = Client()
        start = client.post("/accounts/google/login/")
        self.assertEqual(start.status_code, 302)
        state = parse_qs(urlsplit(start.headers["Location"]).query)["state"][0]

        def fake_no_http_session(_self: object) -> _FakeProviderSession:
            return _FakeProviderSession({})

        def fake_access_token(
            _self: object, code: object, pkce_code_verifier: object = None
        ) -> dict[str, str]:
            del code, pkce_code_verifier
            return {
                "access_token": SYNTHETIC_ACCESS_TOKEN,
                "token_type": "Bearer",
                "id_token": id_token,
            }

        with ExitStack() as stack:
            stack.enter_context(
                patch.object(
                    ConsolidatingSocialAccountAdapter,
                    "get_requests_session",
                    fake_no_http_session,
                )
            )
            stack.enter_context(patch.object(OAuth2Client, "get_access_token", fake_access_token))
            stack.enter_context(patch("core.db_router.replica_has_replayed", return_value=True))
            if combined_cycle_write("default"):
                stack.enter_context(
                    patch(
                        "core.db_router.primary_wal_lsn",
                        side_effect=AssertionError(
                            "Session CTE must return WAL LSN without primary_wal_lsn SELECT"
                        ),
                    )
                )
            routed = stack.enter_context(routed_statements())
            cache_calls = stack.enter_context(count_cache_calls())
            response = client.get(
                "/accounts/google/login/callback/",
                {"code": "synthetic-code", "state": state},
                follow=False,
            )
        return client, response, routed, cache_calls

    def test_direct_tls_google_signup_first_link_and_returning_meet_sql_and_dbp_budgets(
        self,
    ) -> None:
        from django.http import HttpRequest
        from django.utils import timezone

        from core.db_router import READ_YOUR_OWN_WRITES_COOKIE

        self._seed_google_app()
        ConsolidatingSocialAccountAdapter()._db_apps_for_site(HttpRequest())

        # 1. Brand-new Google signup: <= 4 SQL, <= 2 dbp, 0 cache calls on PG.
        signup_token = _synthetic_google_id_token(
            self._base_claims(uid="direct-tls-signup", email="direct.signup@example.invalid")
        )
        s_client, s_resp, s_routed, s_cache = self._run_direct_tls_google_callback(signup_token)
        self.assertEqual(s_resp.status_code, 302)
        created_user = User.objects.get(email="direct.signup@example.invalid")
        self.assertEqual(int(s_client.session["_auth_user_id"]), created_user.pk)
        self.assertEqual(
            [sql for _alias, sql in s_routed.statements if "socialaccount_socialapp" in sql],
            [],
            s_routed.describe(),
        )
        if combined_cycle_write("default"):
            self.assertLessEqual(len(s_routed.statements), 4, s_routed.describe())
            self.assertLessEqual(len(s_routed.primary), 2, s_routed.describe())
            self.assertEqual(s_cache.total, 0, repr(s_cache))
            self.assertIn(READ_YOUR_OWN_WRITES_COOKIE, s_resp.cookies)
            self.assertTrue(s_resp.cookies[READ_YOUR_OWN_WRITES_COOKIE].value)

        # 2. First link of an imported member: <= 4 SQL, <= 2 dbp on PG.
        imported = User.objects.create(
            username="direct.firstlink",
            email="direct.firstlink@example.invalid",
            first_name="Imported",
            last_name="Member",
            date_joined=timezone.now(),
        )
        imported.set_unusable_password()
        imported.save()
        EmailAddress.objects.create(
            user=imported,
            email="direct.firstlink@example.invalid",
            verified=True,
            primary=True,
        )
        link_token = _synthetic_google_id_token(
            self._base_claims(uid="direct-tls-link", email="direct.firstlink@example.invalid")
        )
        l_client, l_resp, l_routed, _l_cache = self._run_direct_tls_google_callback(link_token)
        self.assertEqual(l_resp.status_code, 302)
        self.assertEqual(int(l_client.session["_auth_user_id"]), imported.pk)
        if combined_cycle_write("default"):
            self.assertLessEqual(len(l_routed.statements), 4, l_routed.describe())
            self.assertLessEqual(len(l_routed.primary), 2, l_routed.describe())
            self.assertIn(READ_YOUR_OWN_WRITES_COOKIE, l_resp.cookies)

        # 3. Returning Google login: <= 3 SQL, <= 1 dbp, 0 cache calls on PG.
        returning_token = _synthetic_google_id_token(
            self._base_claims(uid="direct-tls-link", email="direct.firstlink@example.invalid")
        )
        r_client, r_resp, r_routed, r_cache = self._run_direct_tls_google_callback(returning_token)
        self.assertEqual(r_resp.status_code, 302)
        self.assertEqual(int(r_client.session["_auth_user_id"]), imported.pk)
        if combined_cycle_write("default"):
            self.assertLessEqual(len(r_routed.statements), 3, r_routed.describe())
            self.assertLessEqual(len(r_routed.primary), 1, r_routed.describe())
            self.assertEqual(r_cache.total, 0, repr(r_cache))
            self.assertIn(READ_YOUR_OWN_WRITES_COOKIE, r_resp.cookies)

    def test_social_app_cache_uses_24h_ttl_routes_to_standby_without_site_query_and_invalidates(
        self,
    ) -> None:
        from django.http import HttpRequest

        from accounts.auth import _social_app_cache
        from accounts.tests.test_signin_phases import routed_statements

        site, _created = self._seed_google_app()

        self.assertGreaterEqual(_social_app_cache.ttl_seconds, 86400.0)
        _social_app_cache.clear()

        adapter = ConsolidatingSocialAccountAdapter()
        with routed_statements() as cold_routed:
            app = adapter.get_app(HttpRequest(), provider="google")
        self.assertEqual(app.client_id, "synthetic-google-client-id")
        self.assertEqual(cold_routed.primary, [], cold_routed.describe())
        cold_standby = [sql for alias, sql in cold_routed.statements if alias == "standby"]
        self.assertEqual(len(cold_standby), 1, cold_routed.describe())
        self.assertIn("socialaccount_socialapp", cold_standby[0])
        self.assertEqual(
            [sql for sql in cold_standby if 'FROM "django_site"' in sql],
            [],
            cold_routed.describe(),
        )

        with routed_statements() as warm_routed:
            cached_app = adapter.get_app(HttpRequest(), provider="google")
        self.assertEqual(cached_app.pk, app.pk)
        self.assertEqual(warm_routed.statements, [], warm_routed.describe())

        # Mutating SocialApp or SocialApp.sites immediately clears _social_app_cache.
        app.name = "Google Updated"
        app.save(update_fields=["name"])
        refreshed = adapter.get_app(HttpRequest(), provider="google")
        self.assertEqual(refreshed.name, "Google Updated")

        app.sites.remove(site)
        self.assertEqual(adapter.list_apps(HttpRequest(), provider="google"), [])
        app.sites.add(site)
        self.assertEqual(len(adapter.list_apps(HttpRequest(), provider="google")), 1)
