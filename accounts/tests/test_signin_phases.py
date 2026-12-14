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
from datetime import timedelta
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
from django.utils import timezone
from requests import Session as requests_Session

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
from course_management.observability.events import event_schema_version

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
        # The start POST already resolved the provider app in this process.
        app_reads = [sql for sql in trips.statements if "socialaccount_socialapp" in sql]
        self.assertEqual(app_reads, [])

    def test_provider_app_is_read_once_per_process_and_again_after_a_change(self) -> None:
        routes = ImportedAccountSignInTestCase.google_routes(
            uid="google-uid-app-memo",
            email="app.memo@example.invalid",
        )
        app_reads: list[str] = []
        for attempt in range(3):
            if attempt == 2:
                # An operator edit clears the per-process cache at once.
                app = SocialApp.objects.get(provider="google")
                app.name = "Google (edited)"
                app.save()
            client = Client()
            with count_round_trips() as trips:
                state = _start(client, "google")
                response = _finish(client, "google", state, routes)
            self.assertEqual(response.status_code, 302)
            app_reads.append(str(sum("socialaccount_socialapp" in sql for sql in trips.statements)))
        self.assertEqual(app_reads, ["1", "0", "1"])

    def test_removing_the_app_from_the_site_is_seen_by_the_next_request(self) -> None:
        self.assertEqual(Client().post("/accounts/github/login/").status_code, 302)
        app = SocialApp.objects.get(provider="github")
        app.sites.clear()
        self.assertEqual(Client().post("/accounts/github/login/").status_code, 404)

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
        # Shared login rate limiter runs in Redis/management_rate cache: zero
        # transactions and only user/email reads plus the session write.
        self.assertEqual(trips.commits, 0, trips.statements)
        self.assertLessEqual(trips.total, 6, trips.statements)
        # One session write: the new row with its final data (intake 921b7eb3).
        session_statements = [sql for sql in trips.statements if "django_session" in sql]
        self.assertEqual(len(session_statements), 1, session_statements)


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
        # The new key is written, and the old row retired, by the next save
        # (the session middleware's at the response; intake 921b7eb3).
        self.assertTrue(Session.objects.filter(session_key=old_key).exists())
        self.assertFalse(Session.objects.filter(session_key=store.session_key).exists())
        store.save()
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
        # Table names (accounts_user, accounts_usersession) legitimately
        # contain "user" now that the tail attribution logs fingerprints;
        # what must not leak is a user id or address: every field is either
        # a number or an operation.table shape.
        self.assertNotIn("user=", message)
        for part in message.split()[3:]:
            if part.startswith("slow_fp="):
                self.assertRegex(part, r"^[a-z_]+=[a-z0-9_.|]*$")
                continue
            if part.startswith("slow_ms="):
                self.assertRegex(part, r"^[a-z_]+=[\d.,]*$")
                continue
            self.assertRegex(part, r"^[a-z_]+=\d+(\.\d+)?$")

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

    def test_fingerprints_keep_shape_not_data(self) -> None:
        from accounts.signin_phases import _fingerprint

        self.assertEqual(
            _fingerprint('SELECT "x"."id" FROM "courses_courseregistration" WHERE "email" = %s'),
            "select.courses_courseregistration",
        )
        self.assertEqual(
            _fingerprint(
                'UPDATE "django_session" SET "session_data" = %s WHERE "session_key" = %s'
            ),
            "update.django_session",
        )
        self.assertEqual(
            _fingerprint('INSERT INTO "cb_jobs_jobintent" ("handler") VALUES (%s) RETURNING "id"'),
            "insert.cb_jobs_jobintent",
        )
        # Schema-qualified tables keep the table, literals never leak.
        self.assertEqual(
            _fingerprint('SELECT 1 FROM "courses"."c" WHERE "e" = \'a@b.c\''),
            "select.c",
        )
        self.assertEqual(_fingerprint("BEGIN"), "other")
        self.assertEqual(_fingerprint(""), "other")
        self.assertEqual(_fingerprint(None), "other")

    def test_log_line_keeps_the_three_slowest_shapes(self) -> None:
        from accounts.signin_phases import _format

        phases = SignInPhases(started=0.0)
        phases.slow = [
            (1.0, "select.django_session"),
            (30.0, "insert.courses_courseregistration"),
            (5.0, "select.accounts_user"),
            (12.0, "update.django_session"),
        ]
        message = _format(phases, 100.0)
        self.assertIn("slow_ms=30.0,12.0,5.0", message)
        self.assertIn(
            "slow_fp=insert.courses_courseregistration|update.django_session|select.accounts_user",
            message,
        )
        self.assertIn("form_ms=0.0", message)
        self.assertIn("save_ms=0.0", message)

    def test_db_wrapper_records_slow_shapes(self) -> None:
        from accounts.signin_phases import _db_wrapper

        phases = SignInPhases(started=0.0)
        token = _current.set(phases)
        try:
            with connection.execute_wrapper(_db_wrapper):
                with connection.cursor() as cursor:
                    cursor.execute('SELECT 1 AS "a"')
        finally:
            _current.reset(token)
        self.assertEqual(phases.counts["db"], 1)
        self.assertEqual(len(phases.slow), 1)
        self.assertEqual(phases.slow[0][1], "select")
        self.assertGreaterEqual(phases.slow[0][0], 0.0)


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
        # The reverse direction (another account holding uid-1) is already
        # ruled out by the unique (provider, uid) lookup before this check
        # (commit 9cdd50a2), so _provider_uid_conflicts only probes user_id.
        self.assertFalse(_provider_uid_conflicts(_Login("uid-1"), other))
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


# -- intake f4482c77: returning sign-in callbacks ------------------------------

#: AC1 of intake f4482c77, for a returning member whose provider data is
#: unchanged.  Production adds one primary statement these SQLite tests never
#: run: ``SELECT pg_current_wal_lsn()`` for the read-your-own-writes cookie
#: (``core.db_router``), so the local budgets are one lower.
CALLBACK_STATEMENTS = 10 - 1
CALLBACK_PRIMARY_STATEMENTS = 6 - 1


class _ReplicaSettings:
    """``django.conf.settings`` as the router sees it, with a standby configured."""

    def __getattr__(self, name: str) -> Any:
        if name == "DATABASES":
            return {**settings.DATABASES, "replica": settings.DATABASES["default"]}
        return getattr(settings, name)


@dataclass
class _Routed:
    statements: list[tuple[str, str]] = field(default_factory=list)

    @property
    def primary(self) -> list[str]:
        return [sql for alias, sql in self.statements if alias == "primary"]

    def describe(self) -> str:
        return "\n".join(f"{alias:8s} {sql[:140]}" for alias, sql in self.statements)


@contextmanager
def routed_statements() -> Iterator[_Routed]:
    """Record each statement and where the read-replica router would send it.

    The test database has no standby, so the production router is installed
    with a standby alias in its settings and ``db_for_read`` notes its answer
    but returns ``default``.  A write, a read the router sent to the primary,
    and a read that bypassed the router (``using("default")``) count as
    primary.
    """

    from django.db import router as django_router

    from core import db_router

    routed = _Routed()
    decision = threading.local()
    router_db_for_read = db_router.PrimaryReplicaRouter.db_for_read

    def recording_db_for_read(self: Any, model: Any, **hints: Any) -> str:
        decision.alias = router_db_for_read(self, model, **hints)
        return "default"

    def record(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        alias = getattr(decision, "alias", None)
        decision.alias = None
        if db_router._is_write_sql(sql) or alias != "replica":
            routed.statements.append(("primary", sql))
        else:
            routed.statements.append(("standby", sql))
        return execute(sql, params, many, context)

    with (
        patch.object(db_router, "settings", _ReplicaSettings()),
        patch.object(db_router.PrimaryReplicaRouter, "db_for_read", recording_db_for_read),
        patch.dict(django_router.__dict__, {"routers": [db_router.PrimaryReplicaRouter()]}),
        override_settings(OBSERVABILITY_EVENT_BACKENDS=["log"]),
        connection.execute_wrapper(record),
    ):
        yield routed


class ReturningCallbackStatementTests(TransactionTestCase):
    """AC1/AC2 of intake f4482c77: a returning provider sign-in reads the
    standby until it writes the session, and its identity checks stay live.

    Before (same harness): 17 statements, 13 on the primary -- allauth's
    account ``UPDATE`` came first and pinned every later read to the primary.
    """

    def setUp(self) -> None:
        cache.clear()
        _sign_in_apps()
        self.google = ImportedAccountSignInTestCase.google_routes(
            uid="google-uid-returning", email="returning@example.invalid"
        )
        self.github = ImportedAccountSignInTestCase.github_routes(
            uid="github-uid-returning",
            profile_email="returning@example.invalid",
            emails=(("returning@example.invalid", True, True),),
        )
        self.user = User.objects.create_user(
            username="returning-member", email="returning@example.invalid"
        )
        self.user.set_unusable_password()
        self.user.save()
        EmailAddress.objects.create(
            user=self.user, email="returning@example.invalid", verified=True, primary=True
        )
        for provider, routes in (("google", self.google), ("github", self.github)):
            client = Client()
            response = _finish(client, provider, _start(client, provider), routes)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(int(client.session["_auth_user_id"]), self.user.pk)
        # Every request that records an event keeps the per-process schema
        # version warm; its cold read goes to the standby in production
        # (``SchemaVersionReadTests``), which this harness cannot route.
        event_schema_version()

    def _returning(self, provider: str, routes: dict[str, object]) -> tuple[Client, Any, _Routed]:
        client = Client()
        state = _start(client, provider)
        with routed_statements() as routed:
            response = _finish(client, provider, state, routes)
        return client, response, routed

    def _set_last_login(self, age: timedelta) -> None:
        User.objects.filter(pk=self.user.pk).update(last_login=timezone.now() - age)

    def test_returning_callbacks_stay_within_the_statement_budget(self) -> None:
        for provider, routes in (("google", self.google), ("github", self.github)):
            for age in (timedelta(minutes=5), timedelta(days=3)):
                with self.subTest(provider=provider, last_login_age=age):
                    self._set_last_login(age)
                    client, response, routed = self._returning(provider, routes)
                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(int(client.session["_auth_user_id"]), self.user.pk)
                    self.assertLessEqual(
                        len(routed.statements), CALLBACK_STATEMENTS, routed.describe()
                    )
                    self.assertLessEqual(
                        len(routed.primary), CALLBACK_PRIMARY_STATEMENTS, routed.describe()
                    )
                    # The identity and provider-uid checks run before the first write.
                    first_write = next(
                        i for i, (alias, sql) in enumerate(routed.statements) if alias == "primary"
                    )
                    reads = [sql for _alias, sql in routed.statements[:first_write]]
                    self.assertTrue(
                        any(
                            "socialaccount_socialaccount" in sql
                            and ("INNER JOIN" in sql or '"accounts_user"' in sql)
                            for sql in reads
                        ),
                        routed.describe(),
                    )
                    self.assertTrue(
                        any(
                            sql.lstrip().upper().startswith("SELECT")
                            and "NOT" in sql
                            and "socialaccount_socialaccount" in sql
                            for sql in reads
                        ),
                        routed.describe(),
                    )
                    self.assertFalse(
                        any(
                            "socialaccount_socialaccount" in sql
                            and sql.lstrip().upper().startswith("UPDATE")
                            for sql in routed.primary
                        ),
                        routed.describe(),
                    )

    def test_session_key_is_rotated_and_the_old_row_removed(self) -> None:
        client = Client()
        state = _start(client, "google")
        anonymous_key = client.session.session_key
        self.assertIsNotNone(anonymous_key)
        response = _finish(client, "google", state, self.google)
        self.assertEqual(response.status_code, 302)
        signed_in_key = client.session.session_key
        self.assertNotEqual(signed_in_key, anonymous_key)
        self.assertFalse(Session.objects.filter(session_key=anonymous_key).exists())
        self.assertTrue(
            UserSession.objects.filter(session_key=signed_in_key, user_id=self.user.pk).exists()
        )

    def test_quarantine_refuses_the_very_next_sign_in(self) -> None:
        IdentityState.objects.filter(user=self.user).update(
            identity_state=IdentityState.States.QUARANTINED
        )
        for provider, routes in (("google", self.google), ("github", self.github)):
            with self.subTest(provider=provider):
                client, response, _routed = self._returning(provider, routes)
                self.assertEqual(response.status_code, 409)
                self.assertNotIn("_auth_user_id", client.session)

    def test_conflicting_provider_identity_refuses_the_very_next_sign_in(self) -> None:
        # The account now also holds a different Google identity.
        SocialAccount.objects.create(user=self.user, provider="google", uid="google-uid-other")
        stored = SocialAccount.objects.get(provider="google", uid="google-uid-returning")
        client, response, _routed = self._returning("google", self.google)
        self.assertEqual(response.status_code, 409)
        self.assertNotIn("_auth_user_id", client.session)
        # A refused sign-in writes nothing to the account row.
        self.assertEqual(SocialAccount.objects.get(pk=stored.pk).last_login, stored.last_login)

    def test_deactivated_account_is_refused(self) -> None:
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        client, response, _routed = self._returning("google", self.google)
        self.assertNotIn("_auth_user_id", client.session)
        self.assertNotEqual(response.status_code, 200)

    def test_other_session_revocation_still_finds_the_new_session(self) -> None:
        from accounts.auth import _flush_other_user_sessions

        client, response, _routed = self._returning("google", self.google)
        self.assertEqual(response.status_code, 302)
        revoked_key = client.session.session_key

        class _OtherBrowser:
            session = SessionStore()

        _OtherBrowser.session.create()
        _flush_other_user_sessions(_OtherBrowser(), self.user)

        self.assertFalse(Session.objects.filter(session_key=revoked_key).exists())
        self.assertFalse(UserSession.objects.filter(session_key=revoked_key).exists())
        self.assertNotIn("_auth_user_id", client.session)

    def test_changed_provider_data_is_written(self) -> None:
        stored = SocialAccount.objects.get(provider="google", uid="google-uid-returning")
        changed = ImportedAccountSignInTestCase.google_routes(
            uid="google-uid-returning", email="returning@example.invalid"
        )
        payload = next(iter(changed.values()))
        assert isinstance(payload, dict)
        payload["given_name"] = "Renamed"
        _client, response, routed = self._returning("google", changed)
        self.assertEqual(response.status_code, 302)
        updated = SocialAccount.objects.get(pk=stored.pk)
        self.assertEqual(updated.extra_data["given_name"], "Renamed")
        self.assertGreater(updated.last_login, stored.last_login)
        # The row is written after the checks, inside the primary budget.
        self.assertLessEqual(
            len(routed.primary), CALLBACK_PRIMARY_STATEMENTS + 1, routed.describe()
        )

    def test_token_claims_alone_do_not_rewrite_the_row(self) -> None:
        stored = SocialAccount.objects.get(provider="google", uid="google-uid-returning")
        reissued = ImportedAccountSignInTestCase.google_routes(
            uid="google-uid-returning", email="returning@example.invalid"
        )
        payload = next(iter(reissued.values()))
        assert isinstance(payload, dict)
        payload.update({"iat": 1, "exp": 2, "at_hash": "synthetic"})
        _client, response, _routed = self._returning("google", reissued)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(SocialAccount.objects.get(pk=stored.pk).extra_data, stored.extra_data)

    def test_last_login_is_refreshed_at_least_hourly(self) -> None:
        recent = timezone.now() - timedelta(minutes=10)
        User.objects.filter(pk=self.user.pk).update(last_login=recent)
        self._returning("google", self.google)
        self.assertEqual(User.objects.get(pk=self.user.pk).last_login, recent)

        stale = timezone.now() - timedelta(hours=1, minutes=1)
        User.objects.filter(pk=self.user.pk).update(last_login=stale)
        before = timezone.now()
        self._returning("github", self.github)
        refreshed = User.objects.get(pk=self.user.pk).last_login
        assert refreshed is not None
        self.assertGreaterEqual(refreshed, before)

    def test_an_impersonation_does_not_restore_the_stock_receiver(self) -> None:
        # django-loginas wraps "log in as" in no_update_last_login(), which
        # removed this receiver by its dispatch_uid and reconnected Django's
        # stock one: every later social sign-in in the process wrote last_login.
        from loginas.utils import no_update_last_login

        with no_update_last_login():
            pass
        recent = timezone.now() - timedelta(minutes=10)
        User.objects.filter(pk=self.user.pk).update(last_login=recent)
        self._returning("google", self.google)
        self.assertEqual(User.objects.get(pk=self.user.pk).last_login, recent)

    def test_password_login_still_updates_last_login_every_time(self) -> None:
        member = User.objects.create_user(
            username="password-last-login", email="pw.last@example.invalid", password=PASSWORD
        )
        EmailAddress.objects.create(user=member, email=member.email, verified=True, primary=True)
        recent = timezone.now() - timedelta(minutes=10)
        User.objects.filter(pk=member.pk).update(last_login=recent)
        client = Client()
        client.post("/accounts/login/", {"login": member.email, "password": PASSWORD})
        self.assertEqual(int(client.session["_auth_user_id"]), member.pk)
        refreshed = User.objects.get(pk=member.pk).last_login
        assert refreshed is not None
        self.assertGreater(refreshed, recent)


class SchemaVersionReadTests(TestCase):
    def test_schema_version_reads_the_standby_once_per_process(self) -> None:
        from course_management.observability import events

        databases = {**settings.DATABASES, "replica": settings.DATABASES["default"]}
        with (
            override_settings(DATABASES=databases),
            patch.object(events, "get_str_setting", return_value="7") as read,
        ):
            self.assertEqual(event_schema_version(), "7")
            self.assertEqual(event_schema_version(), "7")
        read.assert_called_once_with("observability.event_schema_version", using="replica")

    def test_a_settings_write_clears_the_process_copy(self) -> None:
        from community_base.config.models import Setting as PackageSetting

        from core.models import OperationalSetting
        from core.ttl_cache import invalidate_ttl_caches_for_model
        from course_management.observability import events

        for model in (OperationalSetting, PackageSetting):
            with self.subTest(model=model._meta.label):
                with patch.object(events, "get_str_setting", side_effect=["1", "2"]):
                    self.assertEqual(event_schema_version(), "1")
                    self.assertTrue(invalidate_ttl_caches_for_model(model))
                    self.assertEqual(event_schema_version(), "2")
                invalidate_ttl_caches_for_model(model)


class ProviderKeepWarmTests(TestCase):
    """AC3 of intake f4482c77: keep-warm never reaches request handling."""

    def tearDown(self) -> None:
        from accounts.auth import stop_provider_keepwarm

        stop_provider_keepwarm()
        super().tearDown()

    def test_a_round_through_an_unreachable_provider_is_swallowed(self) -> None:
        import requests

        from accounts.auth import PROVIDER_KEEPWARM_URLS, keep_provider_connections_warm

        calls: list[tuple[str, Any]] = []

        class _Unreachable(requests.Session):
            def head(self, url: str | bytes, **kwargs: Any) -> requests.Response:  # type: ignore[override]
                calls.append((str(url), kwargs.get("timeout")))
                raise requests.ConnectionError("provider unreachable")

        self.assertEqual(keep_provider_connections_warm(_Unreachable()), 0)
        self.assertEqual([url for url, _ in calls], list(PROVIDER_KEEPWARM_URLS))
        self.assertTrue(all(timeout == (2.0, 5.0) for _, timeout in calls))

    def test_a_round_reuses_the_shared_provider_pool(self) -> None:
        from accounts.auth import _keepwarm_session, _shared_provider_adapter

        session = _keepwarm_session()
        self.assertIs(
            session.get_adapter("https://oauth2.googleapis.com/"), _shared_provider_adapter()
        )
        pooled = _get_pooled_provider_session()
        self.assertIs(pooled.get_adapter("https://api.github.com/"), _shared_provider_adapter())

    def test_keep_warm_covers_every_host_a_callback_calls(self) -> None:
        """A provider moving an endpoint to a new host would silently cold-start
        every callback again; the keep-warm list must follow it."""

        from allauth.socialaccount.providers.github.views import GitHubOAuth2Adapter
        from allauth.socialaccount.providers.google.views import ACCESS_TOKEN_URL

        from accounts.auth import PROVIDER_KEEPWARM_URLS

        warmed = {urlsplit(url).hostname for url in PROVIDER_KEEPWARM_URLS}
        github = GitHubOAuth2Adapter(RequestFactory().get("/"))
        called = {
            urlsplit(url).hostname
            for url in (
                ACCESS_TOKEN_URL,
                github.access_token_url,
                github.profile_url,
                github.emails_url,
            )
        }
        self.assertLessEqual(called, warmed)

    def test_keep_warm_never_spends_the_anonymous_github_api_quota(self) -> None:
        """2026-12-09: ``HEAD https://api.github.com/`` from every worker used
        up the host's 60 anonymous REST calls an hour and content sync got 403.
        ``/rate_limit`` is the only API path GitHub does not charge."""

        from accounts.auth import PROVIDER_KEEPWARM_URLS

        api = [url for url in PROVIDER_KEEPWARM_URLS if urlsplit(url).hostname == "api.github.com"]
        self.assertEqual(api, ["https://api.github.com/rate_limit"])

    def test_off_unless_enabled(self) -> None:
        from accounts.auth import start_provider_keepwarm

        with override_settings(SOCIAL_PROVIDER_KEEPWARM=False):
            self.assertFalse(start_provider_keepwarm())

    def test_failing_keep_warm_thread_leaves_sign_in_working(self) -> None:
        import requests

        from accounts import auth

        rounds = threading.Event()

        def unreachable(session: Any = None) -> int:
            rounds.set()
            raise requests.ConnectionError("provider unreachable")

        with (
            override_settings(SOCIAL_PROVIDER_KEEPWARM=True),
            patch.object(auth, "PROVIDER_KEEPWARM_INTERVAL", (0.01, 0.02)),
            patch.object(auth, "keep_provider_connections_warm", unreachable),
        ):
            self.assertTrue(auth.start_provider_keepwarm())
            self.assertFalse(auth.start_provider_keepwarm())  # one per process
            self.assertTrue(rounds.wait(5))
            assert auth._keepwarm_thread is not None
            self.assertTrue(auth._keepwarm_thread.is_alive())

            _sign_in_apps()
            routes = ImportedAccountSignInTestCase.google_routes(
                uid="google-uid-keepwarm", email="keepwarm@example.invalid"
            )
            client = Client()
            response = _finish(client, "google", _start(client, "google"), routes)
        self.assertEqual(response.status_code, 302)
        self.assertIn("_auth_user_id", client.session)

    def test_sign_in_requests_default_to_the_provider_timeouts(self) -> None:
        session = _get_pooled_provider_session()
        with patch.object(requests_Session, "request", autospec=True) as request:
            session.request("POST", "https://oauth2.googleapis.com/token")
        self.assertEqual(request.call_args.kwargs["timeout"], (2.0, 5.0))


class SignInStartReadsStandbyTests(TransactionTestCase):
    """Item 4 of intake f4482c77: the start POST reads the standby until it writes."""

    def setUp(self) -> None:
        cache.clear()
        _sign_in_apps()

    def test_start_post_writes_only_the_session_on_the_primary(self) -> None:
        for provider in ("google", "github"):
            with self.subTest(provider=provider):
                client = Client()
                with routed_statements() as routed:
                    response = client.post(f"/accounts/{provider}/login/")
                self.assertEqual(response.status_code, 302)
                self.assertTrue(
                    all(
                        sql.lstrip().upper().startswith(("INSERT", "UPDATE"))
                        for sql in routed.primary
                    ),
                    routed.describe(),
                )
