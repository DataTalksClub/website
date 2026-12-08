"""Sign-in latency: phase timing and primary round trips (intake 9faef1b6).

The primary database is a network hop from the web containers, so on the
sign-in routes every statement, ``BEGIN`` and ``COMMIT`` is a visible cost.
These tests pin what the site owns: the round trips a sign-in spends with
autocommit (``TransactionTestCase``, as in production), the session store's
single-statement writes, the hasher order, and the per-phase log line.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount, SocialApp
from allauth.socialaccount.providers.oauth2.client import OAuth2Client
from django.conf import settings
from django.contrib.auth import HASH_SESSION_KEY, get_user
from django.contrib.auth.hashers import Argon2PasswordHasher, PBKDF2PasswordHasher
from django.contrib.sessions.backends.db import SessionStore as StockSessionStore
from django.contrib.sessions.models import Session
from django.contrib.sites.models import Site
from django.core.cache import cache
from django.db import connection, transaction
from django.db.backends.base.base import BaseDatabaseWrapper
from django.test import Client, RequestFactory, TestCase, TransactionTestCase, override_settings

from accounts.auth import (
    ConsolidatingSocialAccountAdapter,
    _get_pooled_provider_session,
    _has_unresolved_email_collision,
    _provider_uid_conflicts,
)
from accounts.models import User, UserSession
from accounts.password_hashing import OwaspArgon2idPasswordHasher, restamp_sessions_after_rehash
from accounts.session_store import SessionStore
from accounts.signals import _map_session_to_user
from accounts.signin_phases import SignInPhases, _current, _timed_commits, timed
from accounts.tests.test_imported_account_social_matching import (
    SYNTHETIC_ACCESS_TOKEN,
    ImportedAccountSignInTestCase,
    _FakeProviderSession,
)
from accounts_ext.models import IdentityState

PASSWORD = "synthetic-password-9faef1b6"


@dataclass
class _RoundTrips:
    statements: list[str] = field(default_factory=list)
    commits: int = 0

    @property
    def total(self) -> int:
        # Each COMMIT under autocommit is preceded by its own BEGIN.
        return len(self.statements) + 2 * self.commits


@contextmanager
def count_round_trips() -> Iterator[_RoundTrips]:
    trips = _RoundTrips()
    original_commit = BaseDatabaseWrapper.commit

    def counting_commit(wrapper: BaseDatabaseWrapper) -> None:
        trips.commits += 1
        original_commit(wrapper)

    def record(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        trips.statements.append(sql)
        return execute(sql, params, many, context)

    with (
        connection.execute_wrapper(record),
        patch.object(BaseDatabaseWrapper, "commit", counting_commit),
    ):
        yield trips


def _sign_in_apps() -> None:
    site, _ = Site.objects.get_or_create(
        pk=settings.SITE_ID,
        defaults={"domain": "testserver", "name": "testserver"},
    )
    for provider in ("google", "github"):
        app = SocialApp.objects.create(
            provider=provider,
            name=provider,
            client_id=f"synthetic-{provider}-client-id",
            secret="synthetic-not-a-secret",
        )
        app.sites.add(site)


def _start(client: Client, provider: str) -> str:
    start = client.post(f"/accounts/{provider}/login/")
    return parse_qs(urlsplit(start.headers["Location"]).query)["state"][0]


def _finish(client: Client, provider: str, state: str, routes: dict[str, object]) -> Any:
    def fake_access_token(
        _self: object, code: object, pkce_code_verifier: object = None
    ) -> dict[str, str]:
        del code, pkce_code_verifier
        return {"access_token": SYNTHETIC_ACCESS_TOKEN}

    with (
        patch.object(
            ConsolidatingSocialAccountAdapter,
            "get_requests_session",
            lambda _self: _FakeProviderSession(routes),
        ),
        patch.object(OAuth2Client, "get_access_token", fake_access_token),
    ):
        return client.get(
            f"/accounts/{provider}/login/callback/",
            {"code": "synthetic-code", "state": state},
            follow=False,
        )


class SignInRoundTripBudgetTests(TransactionTestCase):
    """Autocommit round trips per sign-in, as production runs them.

    Before intake 9faef1b6: returning OAuth sign-in 33, first link of an
    imported account 57, password login 29 (statements + BEGIN/COMMIT pairs).
    """

    def setUp(self) -> None:
        cache.clear()
        _sign_in_apps()

    def test_returning_oauth_sign_in_round_trips(self) -> None:
        routes = ImportedAccountSignInTestCase.google_routes(
            uid="google-uid-round-trips",
            email="round.trips@example.invalid",
        )
        first_client = Client()
        first_state = _start(first_client, "google")
        with count_round_trips() as signup:
            first = _finish(first_client, "google", first_state, routes)
        self.assertEqual(first.status_code, 302)
        # Most production callbacks are first sign-ins (a new account): the
        # three account lookups share one UNION and both "claimed" checks one
        # EXISTS query (was 24 before the second pass of intake 9faef1b6).
        self.assertEqual(signup.commits, 0, signup.statements)
        self.assertLessEqual(signup.total, 20, signup.statements)

        client = Client()
        state = _start(client, "google")
        with count_round_trips() as trips:
            response = _finish(client, "google", state, routes)

        self.assertEqual(response.status_code, 302)
        self.assertIn("_auth_user_id", client.session)
        self.assertEqual(trips.commits, 0, trips.statements)
        self.assertLessEqual(trips.total, 14, trips.statements)
        self.assertFalse(any("SAVEPOINT" in sql for sql in trips.statements))
        app_reads = [sql for sql in trips.statements if "socialaccount_socialapp" in sql]
        self.assertEqual(len(app_reads), 1, app_reads)

    def test_provider_app_is_read_once_per_request_and_again_next_request(self) -> None:
        routes = ImportedAccountSignInTestCase.google_routes(
            uid="google-uid-app-memo",
            email="app.memo@example.invalid",
        )
        for _attempt in range(2):
            client = Client()
            state = _start(client, "google")
            with count_round_trips() as trips:
                response = _finish(client, "google", state, routes)
            self.assertEqual(response.status_code, 302)
            app_reads = [sql for sql in trips.statements if "socialaccount_socialapp" in sql]
            self.assertEqual(len(app_reads), 1, app_reads)

    def test_password_login_round_trips(self) -> None:
        user = User.objects.create_user(
            username="round-trip-password",
            email="password.trips@example.invalid",
            password=PASSWORD,
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        client = Client()
        client.get("/accounts/login/")

        with count_round_trips() as trips:
            client.post(
                "/accounts/login/",
                {"login": "password.trips@example.invalid", "password": PASSWORD},
            )

        self.assertEqual(int(client.session["_auth_user_id"]), user.pk)
        # One transaction remains: the shared, serialized login rate limiter.
        self.assertEqual(trips.commits, 1, trips.statements)
        self.assertLessEqual(trips.total, 16, trips.statements)
        session_statements = [sql for sql in trips.statements if "django_session" in sql]
        self.assertEqual(len(session_statements), 2, session_statements)


class SessionStoreTests(TransactionTestCase):
    def test_writes_are_single_statements_outside_a_transaction(self) -> None:
        store = SessionStore()
        with count_round_trips() as created:
            store["k"] = "v"
            store.create()
        self.assertEqual(created.commits, 0)
        self.assertEqual(len(created.statements), 1)
        self.assertTrue(created.statements[0].startswith("INSERT"))

        with count_round_trips() as saved:
            store["k"] = "w"
            store.save()
        self.assertEqual((len(saved.statements), saved.commits), (1, 0))
        self.assertTrue(saved.statements[0].startswith("UPDATE"))

        key = store.session_key
        with count_round_trips() as deleted:
            store.delete()
        self.assertEqual((len(deleted.statements), deleted.commits), (1, 0))
        self.assertTrue(deleted.statements[0].startswith("DELETE"))
        self.assertFalse(Session.objects.filter(session_key=key).exists())

    def test_sessions_stay_readable_by_the_stock_store(self) -> None:
        ours = SessionStore()
        ours["member"] = 7
        ours.create()
        self.assertEqual(StockSessionStore(ours.session_key)["member"], 7)

        stock = StockSessionStore()
        stock["member"] = 8
        stock.create()
        self.assertEqual(SessionStore(stock.session_key)["member"], 8)

    def test_cycled_key_replaces_the_old_row(self) -> None:
        store = SessionStore()
        store["k"] = "v"
        store.create()
        old_key = store.session_key
        store.cycle_key()
        self.assertNotEqual(store.session_key, old_key)
        self.assertFalse(Session.objects.filter(session_key=old_key).exists())
        self.assertEqual(SessionStore(store.session_key)["k"], "v")

    def test_key_collision_is_retried_on_a_new_key(self) -> None:
        taken = SessionStore()
        taken.create()
        store = SessionStore()
        with patch.object(
            SessionStore,
            "_get_new_session_key",
            side_effect=[taken.session_key, "b" * 32],
        ):
            store.create()
        self.assertEqual(store.session_key, "b" * 32)

    def test_saving_a_vanished_session_is_an_update_error(self) -> None:
        from django.contrib.sessions.backends.base import UpdateError

        store = SessionStore()
        store.create()
        Session.objects.filter(session_key=store.session_key).delete()
        store["k"] = "v"
        with self.assertRaises(UpdateError):
            store.save()

    def test_collision_inside_a_transaction_keeps_that_transaction_usable(self) -> None:
        from django.contrib.sessions.backends.base import CreateError

        taken = SessionStore()
        taken.create()
        with transaction.atomic():
            store = SessionStore(taken.session_key)
            with self.assertRaises(CreateError):
                store.save(must_create=True)
            self.assertTrue(Session.objects.filter(session_key=taken.session_key).exists())


class UserSessionMappingTests(TransactionTestCase):
    def test_new_key_is_one_insert_and_a_known_key_is_repointed(self) -> None:
        first = User.objects.create_user(username="map-first", email="map.first@example.invalid")
        second = User.objects.create_user(username="map-second", email="map.second@example.invalid")
        with count_round_trips() as trips:
            _map_session_to_user("s" * 32, first.pk)
        self.assertEqual((len(trips.statements), trips.commits), (1, 0))

        _map_session_to_user("s" * 32, second.pk)
        self.assertEqual(UserSession.objects.get(session_key="s" * 32).user_id, second.pk)


class PasswordHasherTests(TestCase):
    def test_argon2id_at_an_owasp_configuration_is_preferred(self) -> None:
        from argon2 import extract_parameters

        from website.settings import base

        self.assertEqual(
            base.PASSWORD_HASHERS[0],
            "accounts.password_hashing.OwaspArgon2idPasswordHasher",
        )
        self.assertIn("django.contrib.auth.hashers.PBKDF2PasswordHasher", base.PASSWORD_HASHERS)
        # Exactly one hasher may own the "argon2" algorithm name.
        self.assertNotIn("django.contrib.auth.hashers.Argon2PasswordHasher", base.PASSWORD_HASHERS)
        encoded = OwaspArgon2idPasswordHasher().encode(PASSWORD, "syntheticsalt9faef1b6")
        self.assertTrue(encoded.startswith("argon2$argon2id$"))
        params = extract_parameters(encoded.removeprefix("argon2"))
        # OWASP Password Storage Cheat Sheet: m=7168 (7 MiB), t=5, p=1.
        self.assertEqual(
            (params.memory_cost, params.time_cost, params.parallelism),
            (7168, 5, 1),
        )

    def test_pbkdf2_hash_is_upgraded_to_argon2id_on_successful_login(self) -> None:
        from website.settings import base

        with override_settings(PASSWORD_HASHERS=base.PASSWORD_HASHERS):
            pbkdf2 = PBKDF2PasswordHasher()
            user = User.objects.create_user(
                username="hash-upgrade",
                email="hash.upgrade@example.invalid",
            )
            # A low iteration count keeps the test fast; the algorithm is real.
            user.password = pbkdf2.encode(PASSWORD, pbkdf2.salt(), iterations=1000)
            user.save(update_fields=["password"])

            self.assertFalse(user.check_password("not-the-password"))
            self.assertTrue(user.password.startswith("pbkdf2_sha256$"))
            self.assertTrue(user.check_password(PASSWORD))
            user.refresh_from_db()
            self.assertIn("$m=7168,t=5,p=1$", user.password)
            self.assertTrue(user.check_password(PASSWORD))

    def test_django_default_argon2_hash_verifies_and_moves_to_owasp_parameters(self) -> None:
        from website.settings import base

        with override_settings(PASSWORD_HASHERS=base.PASSWORD_HASHERS):
            user = User.objects.create_user(
                username="argon-upgrade",
                email="argon.upgrade@example.invalid",
            )
            user.password = Argon2PasswordHasher().encode(PASSWORD, "syntheticsalt9faef1b6")
            user.save(update_fields=["password"])
            self.assertIn("$m=102400,t=2,p=8$", user.password)

            self.assertFalse(user.check_password("not-the-password"))
            user.refresh_from_db()
            self.assertIn("$m=102400,t=2,p=8$", user.password)
            self.assertTrue(user.check_password(PASSWORD))
            user.refresh_from_db()
            self.assertIn("$m=7168,t=5,p=1$", user.password)


@override_settings(
    PASSWORD_HASHERS=[
        "accounts.password_hashing.OwaspArgon2idPasswordHasher",
        "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    ]
)
class PasswordUpgradeKeepsSessionsTests(TestCase):
    """A hash upgrade at login must not log the member out elsewhere."""

    def setUp(self) -> None:
        cache.clear()
        self.user = User.objects.create_user(
            username="upgrade-sessions",
            email="upgrade.sessions@example.invalid",
        )
        pbkdf2 = PBKDF2PasswordHasher()
        self.user.password = pbkdf2.encode(PASSWORD, pbkdf2.salt(), iterations=1000)
        self.user.save(update_fields=["password"])
        EmailAddress.objects.create(
            user=self.user, email=self.user.email, verified=True, primary=True
        )

    def _signed_in_browser(self) -> Client:
        browser = Client()
        browser.force_login(self.user)
        self.assertEqual(self._whoami(browser), self.user.pk)
        return browser

    @staticmethod
    def _whoami(browser: Client) -> int | None:
        # Django's own session check, exactly as a request would run it.
        request = RequestFactory().get("/")
        request.session = SessionStore(
            session_key=browser.cookies[settings.SESSION_COOKIE_NAME].value
        )
        return get_user(request).pk

    def test_other_browser_stays_signed_in_after_upgrade_on_login(self) -> None:
        other = self._signed_in_browser()
        foreign = User.objects.create_user(
            username="upgrade-bystander", email="upgrade.bystander@example.invalid"
        )
        bystander = Client()
        bystander.force_login(foreign)

        response = Client().post(
            "/accounts/login/",
            {"login": self.user.email, "password": PASSWORD},
        )

        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.assertIn("$m=7168,t=5,p=1$", self.user.password)
        self.assertEqual(self._whoami(other), self.user.pk)
        self.assertEqual(self._whoami(bystander), foreign.pk)

    def test_real_password_change_still_signs_other_browsers_out(self) -> None:
        other = self._signed_in_browser()
        self.user.set_password("a-different-synthetic-password")
        self.user.save(update_fields=["password"])
        self.assertIsNone(self._whoami(other))

    def test_wrong_password_rehashes_nothing(self) -> None:
        other = self._signed_in_browser()
        before = self.user.password
        Client().post("/accounts/login/", {"login": self.user.email, "password": "wrong-synthetic"})
        self.user.refresh_from_db()
        self.assertEqual(self.user.password, before)
        self.assertEqual(self._whoami(other), self.user.pk)

    def test_restamp_skips_sessions_signed_with_another_hash(self) -> None:
        browser = self._signed_in_browser()
        key = browser.session.session_key
        stale = SessionStore(session_key=key)
        stale[HASH_SESSION_KEY] = "not-the-current-hash"
        stale.save()
        previous = self.user.get_session_auth_hash()
        self.user.set_password(PASSWORD)
        self.user.save(update_fields=["password"])

        self.assertEqual(restamp_sessions_after_rehash(self.user, previous), 0)
        self.assertEqual(SessionStore(session_key=key)[HASH_SESSION_KEY], "not-the-current-hash")


class SignInPhaseLogTests(TestCase):
    def setUp(self) -> None:
        cache.clear()

    def test_password_login_logs_its_phases_without_identifying_data(self) -> None:
        user = User.objects.create_user(
            username="phase-log",
            email="phase.log@example.invalid",
            password=PASSWORD,
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)

        with self.assertLogs("accounts.signin_phases", level="INFO") as logs:
            self.client.post(
                "/accounts/login/",
                {"login": "phase.log@example.invalid", "password": PASSWORD},
            )

        self.assertEqual(len(logs.records), 1)
        message = logs.records[0].getMessage()
        self.assertTrue(
            message.startswith("signin_phases route=/accounts/login/ method=POST status=302 ")
        )
        for name in (
            "total_ms=",
            "provider_ms=",
            "hash_ms=",
            "hash_n=1",
            "db_ms=",
            "db_n=",
            "session_db_ms=",
            "ratelimit_db_ms=",
            "signal_ms=",
            "other_ms=",
        ):
            self.assertIn(name, message)
        session_key = self.client.session.session_key
        for secret in ("phase.log", "example.invalid", PASSWORD, session_key):
            self.assertNotIn(secret, message)
        self.assertNotIn("user", message)

    def test_other_requests_are_not_measured(self) -> None:
        with patch("accounts.signin_phases.logger") as phase_logger:
            self.client.get("/accounts/login/")
        phase_logger.info.assert_not_called()

    def test_registration_get_and_finish_post_are_not_measured(self) -> None:
        from django.test import RequestFactory

        from accounts.signin_phases import measured_label

        factory = RequestFactory()
        self.assertEqual(
            measured_label(factory.post("/courses/register/ml-zoomcamp/")), "registration_phases"
        )
        self.assertIsNone(measured_label(factory.get("/courses/register/ml-zoomcamp/")))
        self.assertIsNone(measured_label(factory.post("/courses/register/finish/abc/")))
        self.assertEqual(measured_label(factory.post("/accounts/login/")), "signin_phases")

    def test_commits_are_timed_and_the_connection_is_restored(self) -> None:
        class _Connection:
            def __init__(self) -> None:
                self.commits = 0

            def commit(self) -> None:
                self.commits += 1

        conn = _Connection()
        phases = SignInPhases(started=0.0)
        token = _current.set(phases)
        try:
            with _timed_commits(conn):
                conn.commit()
        finally:
            _current.reset(token)
        conn.commit()
        self.assertEqual(conn.commits, 2)
        self.assertEqual(phases.counts["commit"], 1)
        self.assertNotIn("commit", conn.__dict__)

    def test_timed_blocks_exclude_nested_sql(self) -> None:
        phases = SignInPhases(started=0.0)
        token = _current.set(phases)
        try:
            with timed("hash"):
                phases.add("db", 10_000.0)
        finally:
            _current.reset(token)
        self.assertEqual(phases.totals["hash"], 0.0)


class ProviderSessionTests(TestCase):
    def test_threads_share_one_pool_but_not_session_state(self) -> None:
        sessions: list[Any] = []
        thread = threading.Thread(target=lambda: sessions.append(_get_pooled_provider_session()))
        thread.start()
        thread.join()
        here = _get_pooled_provider_session()
        self.assertIsNot(here, sessions[0])
        self.assertIs(here.get_adapter("https://"), sessions[0].get_adapter("https://"))

    def test_provider_calls_get_the_timeout_and_are_timed(self) -> None:
        session = _get_pooled_provider_session()
        phases = SignInPhases(started=0.0)
        token = _current.set(phases)
        try:
            with patch("requests.Session.request", return_value="response") as sent:
                self.assertEqual(session.request("GET", "https://provider.invalid/"), "response")
        finally:
            _current.reset(token)
        self.assertIn("timeout", sent.call_args.kwargs)
        self.assertEqual(phases.counts["provider"], 1)


class ProviderUidConflictTests(TestCase):
    def test_one_query_answers_both_conflicts(self) -> None:
        member = User.objects.create_user(username="uid-member", email="uid.m@example.invalid")
        other = User.objects.create_user(username="uid-other", email="uid.o@example.invalid")

        class _Login:
            def __init__(self, uid: str) -> None:
                self.account = SocialAccount(provider="github", uid=uid)

        self.assertFalse(_provider_uid_conflicts(_Login("uid-1"), member))
        SocialAccount.objects.create(user=member, provider="github", uid="uid-1")
        self.assertFalse(_provider_uid_conflicts(_Login("uid-1"), member))
        with self.assertNumQueries(1):
            self.assertTrue(_provider_uid_conflicts(_Login("uid-2"), member))
        self.assertTrue(_provider_uid_conflicts(_Login("uid-1"), other))
        SocialAccount.objects.create(user=other, provider="google", uid="uid-1")
        self.assertFalse(
            _provider_uid_conflicts(
                _Login("uid-3"),
                User.objects.create_user(username="uid-third", email="uid.t@example.invalid"),
            )
        )


class EmailCollisionTests(TestCase):
    def test_an_account_without_an_identity_row_is_still_compared(self) -> None:
        member = User.objects.create_user(username="col-member", email="collide@example.invalid")
        rowless = User.objects.create_user(username="col-rowless", email="Collide@Example.Invalid")
        IdentityState.objects.filter(user=rowless).delete()

        self.assertTrue(
            _has_unresolved_email_collision(email="collide@example.invalid", user_id=member.pk)
        )
        self.assertFalse(
            _has_unresolved_email_collision(email="someone.else@example.invalid", user_id=member.pk)
        )

    def test_an_absorbed_account_with_an_empty_key_does_not_collide(self) -> None:
        member = User.objects.create_user(username="abs-member", email="absorbed@example.invalid")
        absorbed = User.objects.create_user(username="abs-old", email="absorbed@example.invalid ")
        IdentityState.objects.filter(user=absorbed).update(
            normalized_email="",
            identity_state=IdentityState.States.ABSORBED,
        )

        self.assertFalse(
            _has_unresolved_email_collision(email="absorbed@example.invalid", user_id=member.pk)
        )
