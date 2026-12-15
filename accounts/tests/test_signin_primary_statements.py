"""Sign-in writes on the primary: one session statement, leaner sign-up and first link.

Intake 921b7eb3.  Captured before the change in this harness (autocommit as
production, the read-replica router recording where each statement goes,
caught-up standby), PostgreSQL 16:

* every sign-in: ``INSERT`` new session (old data), ``DELETE`` old session,
  ``INSERT`` UserSession, ``UPDATE`` last_login, response ``UPDATE`` session;
* Google sign-up: 13 primary (user, identity row, social account, three
  email-address reads, the address, then the five above minus nothing);
* first link of an imported account: 21 primary in two transactions.

Now the session work is one statement on PostgreSQL (a data-modifying
``WITH``: insert the new row with its final data, delete the old one, record
the UserSession row and stamp ``last_login``), the sign-up skips the address
reads it already answered and writes ``last_login`` in its INSERT, and the
first link is one transaction without allauth's full ``User`` save.
Production adds ``SELECT pg_current_wal_lsn()`` for the read-your-own-writes
cookie, which this harness stubs, so its budgets are one lower than the
intake's.
"""

from __future__ import annotations

import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch
from urllib.parse import quote

from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.signals import social_account_added
from django.contrib.auth.signals import user_logged_in
from django.contrib.sessions.models import Session
from django.core.cache import cache, caches
from django.db.models.signals import post_save
from django.test import Client, TransactionTestCase

from accounts.models import User, UserSession
from accounts.session_store import SessionStore, combined_cycle_write
from accounts.tests.test_imported_account_social_matching import ImportedAccountSignInTestCase
from accounts.tests.test_signin_phases import (
    PASSWORD,
    _finish,
    _Routed,
    _sign_in_apps,
    _start,
    count_round_trips,
    routed_statements,
)
from accounts_ext.models import IdentityState
from course_management.observability.events import event_schema_version

#: AC3 budgets minus production's LSN read.
SIGNUP_PRIMARY = 7 - 1
FIRST_LINK_PRIMARY = 8 - 1
#: Without data-modifying ``WITH`` (SQLite) the deferred session write is the
#: insert, the old row's delete and the UserSession insert in turn.
SEQUENTIAL_EXTRA = 2

SESSION_TABLES = ('"django_session"', '"accounts_usersession"')

google_routes = ImportedAccountSignInTestCase.google_routes
github_routes = ImportedAccountSignInTestCase.github_routes


def _primary(routed: _Routed) -> list[str]:
    return [sql for sql in routed.primary if sql.strip().upper() != "BEGIN"]


def _session_writes(routed: _Routed) -> list[str]:
    return [
        sql
        for sql in _primary(routed)
        if any(table in sql for table in SESSION_TABLES)
        and not sql.lstrip("( ").upper().startswith("SELECT")
    ]


def _last_login_updates(routed: _Routed) -> list[str]:
    return [
        sql for sql in _primary(routed) if sql.startswith('UPDATE "accounts_user" SET "last_login"')
    ]


@contextmanager
def _caught_up_routing() -> Iterator[_Routed]:
    """The production router with a standby that has replayed every write."""

    with (
        patch("core.db_router.primary_wal_lsn", return_value="0/1"),
        patch("core.db_router.replica_has_replayed", return_value=True),
        routed_statements() as routed,
    ):
        yield routed


def _budget(primary_budget: int) -> int:
    return primary_budget + (0 if combined_cycle_write("default") else SEQUENTIAL_EXTRA)


class _SignInCase(TransactionTestCase):
    def setUp(self) -> None:
        cache.clear()
        caches["management_rate"].clear()
        _sign_in_apps()
        # One sign-up warms the per-process provider-app and settings caches.
        warm = Client()
        _finish(
            warm,
            "google",
            _start(warm, "google"),
            google_routes(uid="warm-921b", email="warm-921b@example.invalid"),
        )
        event_schema_version()

    def _callback(
        self, provider: str, routes: dict[str, object], *, cookies: dict[str, str] | None = None
    ) -> tuple[Client, Any, _Routed, str | None, int]:
        client = Client()
        for name, value in (cookies or {}).items():
            client.cookies[name] = value
        state = _start(client, provider)
        pre_login_key = client.session.session_key
        with _caught_up_routing() as routed, count_round_trips() as trips:
            response = _finish(client, provider, state, routes)
        return client, response, routed, pre_login_key, trips.commits

    def _imported(self, email: str, **fields: Any) -> User:
        user = User.objects.create(
            username=email.split("@")[0], email=email, first_name="I", last_name="M", **fields
        )
        user.set_unusable_password()
        user.save()
        EmailAddress.objects.create(user=user, email=email, verified=True, primary=True)
        return user

    def assert_signed_in(self, client: Client, user: User) -> None:
        self.assertEqual(int(client.session["_auth_user_id"]), user.pk)

    def assert_pre_login_key_is_dead(self, client: Client, pre_login_key: str | None) -> None:
        """Session fixation: the key the visitor had before signing in is gone."""

        self.assertIsNotNone(pre_login_key)
        self.assertNotEqual(client.session.session_key, pre_login_key)
        self.assertFalse(Session.objects.filter(session_key=pre_login_key).exists())
        replay = Client()
        replay.cookies["sessionid"] = str(pre_login_key)
        self.assertNotIn("_auth_user_id", replay.session.load())
        self.assertTrue(UserSession.objects.filter(session_key=client.session.session_key).exists())


class SessionCycleTests(_SignInCase):
    """AC1: one session write per sign-in, fixation protection unchanged."""

    def test_every_sign_in_shape_writes_the_session_once(self) -> None:
        returning = self._imported("returning-921b@example.invalid")
        SocialAccount.objects.create(user=returning, provider="google", uid="g-ret-921b")
        imported = self._imported("imported-921b@example.invalid")
        shapes = {
            "signup": ("google", google_routes(uid="g-new-921b", email="new-921b@example.invalid")),
            "first_link": (
                "google",
                google_routes(uid="g-imp-921b", email="imported-921b@example.invalid"),
            ),
            "returning": (
                "google",
                google_routes(uid="g-ret-921b", email="returning-921b@example.invalid"),
            ),
        }
        for shape, (provider, routes) in shapes.items():
            with self.subTest(shape=shape):
                client, response, routed, pre_login_key, _ = self._callback(provider, routes)
                self.assertEqual(response.status_code, 302)
                self.assert_pre_login_key_is_dead(client, pre_login_key)
                writes = _session_writes(routed)
                if combined_cycle_write("default"):
                    # Was INSERT, DELETE, UserSession INSERT, response UPDATE.
                    self.assertEqual(len(writes), 1, routed.describe())
                    self.assertTrue(writes[0].startswith("WITH"), writes[0])
                    self.assertFalse(_last_login_updates(routed), routed.describe())
                self.assertFalse(
                    [sql for sql in writes if sql.startswith('UPDATE "django_session"')],
                    routed.describe(),
                )
        for user in (imported, returning):
            user.refresh_from_db()
            self.assertIsNotNone(user.last_login)

    def test_password_login_writes_the_session_and_last_login_once(self) -> None:
        user = User.objects.create_user(
            username="pw-921b", email="pw-921b@example.invalid", password=PASSWORD
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        stamps: list[frozenset[str] | None] = []

        def on_save(sender: Any, instance: Any, update_fields: Any = None, **kwargs: Any) -> None:
            if instance.pk == user.pk:
                stamps.append(update_fields)

        post_save.connect(on_save, sender=User, weak=False)
        self.addCleanup(post_save.disconnect, on_save, sender=User)
        client = Client()
        client.get("/accounts/login/")
        # A visitor who browsed before signing in has a stored session.
        session = client.session
        session["browsed"] = True
        session.save()
        pre_login_key = session.session_key
        client.cookies["sessionid"] = str(pre_login_key)
        with _caught_up_routing() as routed:
            client.post(
                "/accounts/login/", {"login": "pw-921b@example.invalid", "password": PASSWORD}
            )
        self.assert_signed_in(client, user)
        self.assert_pre_login_key_is_dead(client, pre_login_key)
        self.assertTrue(client.session.get("browsed"))
        user.refresh_from_db()
        self.assertIsNotNone(user.last_login)
        self.assertIn(frozenset({"last_login"}), [set_ and frozenset(set_) for set_ in stamps])
        writes = _session_writes(routed)
        if combined_cycle_write("default"):
            # Was INSERT, DELETE, UserSession INSERT, last_login UPDATE and the
            # response UPDATE: five statements, now one.
            self.assertEqual(len(writes), 1, routed.describe())
            self.assertIn("last_login", writes[0])
            self.assertFalse(_last_login_updates(routed), routed.describe())
        # Shared rate counter runs in Redis/cache: no APIRate* SQL and no
        # early primary-pinning of the user/email lookups.
        self.assertFalse(
            [sql for sql in routed.primary if "management_auth_api" in sql],
            routed.describe(),
        )
        self.assertFalse(
            [sql for sql in routed.primary if sql.startswith('SELECT "accounts_user"')],
            routed.describe(),
        )

    def test_password_login_invalid_and_throttled_run_zero_primary_sql(self) -> None:
        user = User.objects.create_user(
            username="pw-invalid-921b",
            email="pw-invalid-921b@example.invalid",
            password=PASSWORD,
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        client = Client()
        client.get("/accounts/login/")
        with _caught_up_routing() as routed:
            response = client.post(
                "/accounts/login/",
                {"login": "pw-invalid-921b@example.invalid", "password": "wrong-password"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(routed.primary, [], routed.describe())

        # Exhaust the remaining 9 attempts in the 1-minute window; the 11th is 429 with 0 SQL.
        for _ in range(9):
            client.post(
                "/accounts/login/",
                {"login": "pw-invalid-921b@example.invalid", "password": "wrong-password"},
            )
        with _caught_up_routing() as routed:
            throttled = client.post(
                "/accounts/login/",
                {"login": "pw-invalid-921b@example.invalid", "password": "wrong-password"},
            )
        self.assertEqual(throttled.status_code, 429)
        self.assertEqual(routed.primary, [], routed.describe())

    def test_password_login_falls_back_to_db_rate_limit_when_cache_unavailable(self) -> None:
        from management_auth import rate_counters
        from management_auth.models import APIRateAdmission

        client = Client()
        client.get("/accounts/login/")
        with patch.object(
            rate_counters,
            "reserve",
            side_effect=rate_counters.CounterUnavailable("redis down"),
        ):
            for _ in range(10):
                response = client.post(
                    "/accounts/login/",
                    {"login": "fallback-921b@example.invalid", "password": "wrong-password"},
                )
                self.assertEqual(response.status_code, 200)
            limited = client.post(
                "/accounts/login/",
                {"login": "fallback-921b@example.invalid", "password": "wrong-password"},
            )
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(APIRateAdmission.objects.count(), 10)

    def test_sessions_are_listed_and_revoked_through_user_session_rows(self) -> None:
        """Sign-out everywhere (first link, password rehash) finds every new session."""

        imported = self._imported("everywhere-921b@example.invalid")
        browsers = []
        for _ in range(2):
            browser = Client()
            browser.force_login(imported)
            browsers.append(browser)
        keys = {browser.session.session_key for browser in browsers}
        self.assertEqual(
            set(UserSession.objects.filter(user=imported).values_list("session_key", flat=True)),
            keys,
        )
        client, response, _routed, _key, _ = self._callback(
            "google", google_routes(uid="g-ev-921b", email="everywhere-921b@example.invalid")
        )
        self.assertEqual(response.status_code, 302)
        self.assert_signed_in(client, imported)
        # The first link signed the account's other browsers out.
        self.assertFalse(Session.objects.filter(session_key__in=keys).exists())
        self.assertEqual(
            list(UserSession.objects.filter(user=imported).values_list("session_key", flat=True)),
            [client.session.session_key],
        )
        client.post("/accounts/logout/")
        self.assertFalse(UserSession.objects.filter(user=imported).exists())

    def test_a_cycled_key_that_collides_is_written_under_a_fresh_key(self) -> None:
        taken = SessionStore()
        taken["owner"] = "someone else"
        taken.create()
        store = SessionStore()
        store["k"] = "v"
        store.create()
        old_key = store.session_key
        user = User.objects.create(username="collide-921b", email="collide-921b@example.invalid")
        keys = iter([str(taken.session_key), "f" * 32])
        with patch.object(SessionStore, "_get_new_session_key", lambda _self: next(keys)):
            store.cycle_key()
            self.assertTrue(store.defer_user_mapping(user.pk))
            store.save()
        self.assertEqual(store.session_key, "f" * 32)
        self.assertEqual(SessionStore(str(taken.session_key))["owner"], "someone else")
        self.assertFalse(Session.objects.filter(session_key=old_key).exists())
        self.assertEqual(SessionStore("f" * 32)["k"], "v")
        self.assertEqual(UserSession.objects.get(session_key="f" * 32).user_id, user.pk)

    def test_an_unsaved_cycle_leaves_the_old_row_anonymous_and_flush_retires_it(self) -> None:
        store = SessionStore()
        store["k"] = "v"
        store.create()
        old_key = str(store.session_key)
        store.cycle_key()
        store["_auth_user_id"] = "1"
        # A 5xx response is not saved: nothing signed in was ever written.
        self.assertNotIn("_auth_user_id", SessionStore(old_key).load())
        self.assertTrue(store.defer_user_mapping(0))
        new_key = store.session_key
        store.flush()
        self.assertFalse(Session.objects.filter(session_key=old_key).exists())
        self.assertFalse(UserSession.objects.filter(session_key=new_key).exists())

    def test_login_signals_still_fire(self) -> None:
        logged_in: list[int] = []

        def on_login(sender: Any, request: Any, user: Any, **kwargs: Any) -> None:
            logged_in.append(user.pk)

        user_logged_in.connect(on_login, weak=False)
        self.addCleanup(user_logged_in.disconnect, on_login)
        client, response, _routed, _key, _ = self._callback(
            "google", google_routes(uid="g-sig-921b", email="sig-921b@example.invalid")
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(logged_in, [int(client.session["_auth_user_id"])])


class SignUpTests(_SignInCase):
    """AC3 (sign-up half) and AC4."""

    def test_google_signup_within_the_primary_budget(self) -> None:
        client, response, routed, pre_login_key, commits = self._callback(
            "google", google_routes(uid="g-bud-921b", email="budget-921b@example.invalid")
        )
        self.assertEqual(response.status_code, 302)
        user = User.objects.get(email="budget-921b@example.invalid")
        self.assert_signed_in(client, user)
        self.assert_pre_login_key_is_dead(client, pre_login_key)
        primary = _primary(routed)
        self.assertLessEqual(len(primary), _budget(SIGNUP_PRIMARY), routed.describe())
        self.assertEqual(commits, 0)
        # No email-address read on the primary, no separate last_login UPDATE.
        self.assertFalse(
            [sql for sql in primary if sql.startswith("SELECT") and "account_emailaddress" in sql],
            routed.describe(),
        )
        self.assertFalse(_last_login_updates(routed), routed.describe())
        self.assertIsNotNone(user.last_login)
        self.assertTrue(IdentityState.objects.filter(user=user).exists())
        address = EmailAddress.objects.get(user=user)
        self.assertEqual(
            (address.email, address.verified, address.primary),
            ("budget-921b@example.invalid", True, True),
        )

    def test_github_signup_keeps_every_address_it_used_to(self) -> None:
        """All addresses in one INSERT; the primary is the verified primary one."""

        holder = User.objects.create(username="holder-921b", email="holder-921b@example.invalid")
        EmailAddress.objects.create(
            user=holder, email="held-921b@example.invalid", verified=False, primary=True
        )
        routes = github_routes(
            uid="gh-many-921b",
            profile_email="public-921b@example.invalid",
            emails=(
                ("work-921b@example.invalid", True, True),
                ("home-921b@example.invalid", True, False),
                ("old-921b@example.invalid", False, False),
                # Already held by another account: never added (UNIQUE_EMAIL).
                ("held-921b@example.invalid", False, False),
            ),
        )
        client, response, routed, _key, _ = self._callback("github", routes)
        self.assertEqual(response.status_code, 302)
        user = User.objects.get(pk=int(client.session["_auth_user_id"]))
        addresses = {
            address.email: (address.verified, address.primary)
            for address in EmailAddress.objects.filter(user=user)
        }
        self.assertEqual(
            addresses,
            {
                "public-921b@example.invalid": (False, False),
                "work-921b@example.invalid": (True, True),
                "home-921b@example.invalid": (True, False),
                "old-921b@example.invalid": (False, False),
            },
        )
        # PostgreSQL: user, identity, social account and every address are one
        # data-modifying CTE; elsewhere the addresses are one multi-row INSERT.
        primary = _primary(routed)
        signup = [sql for sql in primary if sql.startswith("WITH u_row AS")]
        if signup:
            self.assertEqual(len(signup), 1, routed.describe())
            self.assertEqual(signup[0].count('INSERT INTO "account_emailaddress"'), 4)
        else:
            inserts = [sql for sql in primary if sql.startswith('INSERT INTO "account_')]
            self.assertEqual(len(inserts), 1, routed.describe())
        self.assertLessEqual(len(_primary(routed)), _budget(SIGNUP_PRIMARY), routed.describe())

    def test_user_created_receivers_still_run(self) -> None:
        created: list[int] = []

        def on_save(sender: Any, instance: Any, **kwargs: Any) -> None:
            if kwargs.get("created"):
                created.append(instance.pk)

        post_save.connect(on_save, sender=User, weak=False)
        self.addCleanup(post_save.disconnect, on_save, sender=User)
        with self.assertLogs("course_management.observability.events", level="INFO") as logs:
            client, response, _routed, _key, _ = self._callback(
                "google", google_routes(uid="g-rcv-921b", email="rcv-921b@example.invalid")
            )
        self.assertEqual(response.status_code, 302)
        user_id = int(client.session["_auth_user_id"])
        self.assertEqual(created, [user_id])
        events = [record.__dict__.get("event") for record in logs.records]
        self.assertIn("auth.user_created", events)
        self.assertIn("auth.login_success", events)

    def test_signup_stores_the_browser_timezone_and_the_next_page_posts_none(self) -> None:
        cases = {
            "Europe/Berlin": "Europe/Berlin",
            # A legacy alias is stored as its current name, as the POST does.
            "Asia/Calcutta": "Asia/Kolkata",
            "Mars/Olympus_Mons": "",
            "": "",
        }
        for index, (cookie, stored) in enumerate(cases.items()):
            with self.subTest(cookie=cookie):
                email = f"tz{index}-921b@example.invalid"
                cookies = {"browser_timezone": quote(cookie, safe="")} if cookie else {}
                client, response, routed, _key, _ = self._callback(
                    "google", google_routes(uid=f"g-tz{index}-921b", email=email), cookies=cookies
                )
                self.assertEqual(response.status_code, 302)
                user = User.objects.get(email=email)
                self.assertEqual(user.preferred_timezone, stored)
                # Stored by the user INSERT itself: no extra UPDATE.
                self.assertFalse(
                    [sql for sql in _primary(routed) if sql.startswith('UPDATE "accounts_user"')],
                    routed.describe(),
                )
                if stored:
                    # The page carries the zone, so timezone_preference.js
                    # has nothing to POST.
                    home = client.get("/")
                    self.assertContains(home, f'data-preferred-timezone="{stored}"')

    def test_github_signup_stores_the_browser_timezone(self) -> None:
        """The provider button writes the cookie for GitHub as well as Google."""

        routes = github_routes(
            uid="gh-tz-921b",
            profile_email="gh-tz-921b@example.invalid",
            emails=(("gh-tz-921b@example.invalid", True, True),),
        )
        client, response, routed, _key, _ = self._callback(
            "github", routes, cookies={"browser_timezone": "America%2FSao_Paulo"}
        )
        self.assertEqual(response.status_code, 302)
        user = User.objects.get(pk=int(client.session["_auth_user_id"]))
        self.assertEqual(user.preferred_timezone, "America/Sao_Paulo")
        self.assertFalse(
            [sql for sql in _primary(routed) if sql.startswith('UPDATE "accounts_user"')],
            routed.describe(),
        )


class FirstLinkTests(_SignInCase):
    """AC3 (first-link half): one transaction, takeover guards unchanged."""

    def test_first_link_within_the_primary_budget_in_one_transaction(self) -> None:
        imported = self._imported("link-921b@example.invalid")
        added: list[int] = []

        def on_added(sender: Any, request: Any, sociallogin: Any, **kwargs: Any) -> None:
            added.append(sociallogin.user.pk)

        social_account_added.connect(on_added, weak=False)
        self.addCleanup(social_account_added.disconnect, on_added)
        client, response, routed, pre_login_key, commits = self._callback(
            "google",
            google_routes(uid="g-link-921b", email="link-921b@example.invalid"),
            cookies={"browser_timezone": "America%2FToronto"},
        )
        self.assertEqual(response.status_code, 302)
        self.assert_signed_in(client, imported)
        self.assert_pre_login_key_is_dead(client, pre_login_key)
        self.assertLessEqual(len(_primary(routed)), _budget(FIRST_LINK_PRIMARY), routed.describe())
        from accounts.session_store import combined_cycle_write as _combined

        # Autocommitted CTE on PostgreSQL (0 commits); atomic block on SQLite (1 commit).
        self.assertEqual(commits, 0 if _combined("default") else 1)
        self.assertEqual(added, [imported.pk])
        imported.refresh_from_db()
        self.assertIsNotNone(imported.last_login)
        self.assertEqual(imported.preferred_timezone, "America/Toronto")
        self.assertEqual(
            SocialAccount.objects.get(provider="google", uid="g-link-921b").user_id, imported.pk
        )
        state = IdentityState.objects.get(user=imported)
        self.assertEqual(state.normalized_email, "link-921b@example.invalid")
        self.assertEqual(state.identity_state, IdentityState.States.ACTIVE)
        # No full save of the account; last_login rides in the session's own
        # write (one statement on PostgreSQL, a separate UPDATE on SQLite's
        # sequential fallback).
        self.assertFalse(
            [sql for sql in _primary(routed) if 'SET "password"' in sql], routed.describe()
        )
        from accounts.session_store import combined_cycle_write as _combined

        allowed_last_login_updates = 0 if _combined("default") else 1
        self.assertLessEqual(
            len(_last_login_updates(routed)), allowed_last_login_updates, routed.describe()
        )

    def test_first_link_keeps_a_saved_timezone(self) -> None:
        imported = self._imported("keep-tz-921b@example.invalid", preferred_timezone="Asia/Tokyo")
        client, response, _routed, _key, _ = self._callback(
            "google",
            google_routes(uid="g-keep-921b", email="keep-tz-921b@example.invalid"),
            cookies={"browser_timezone": "Europe%2FParis"},
        )
        self.assertEqual(response.status_code, 302)
        imported.refresh_from_db()
        self.assertEqual(imported.preferred_timezone, "Asia/Tokyo")

    def test_first_link_ignores_an_invalid_or_missing_browser_timezone(self) -> None:
        for index, cookies in enumerate(({"browser_timezone": "Mars%2FOlympus_Mons"}, {})):
            with self.subTest(cookies=cookies):
                email = f"link-badtz{index}-921b@example.invalid"
                imported = self._imported(email)
                client, response, routed, _key, commits = self._callback(
                    "google",
                    google_routes(uid=f"g-badtz{index}-921b", email=email),
                    cookies=cookies,
                )
                self.assertEqual(response.status_code, 302)
                self.assert_signed_in(client, imported)
                imported.refresh_from_db()
                self.assertEqual(imported.preferred_timezone, "")
                from accounts.session_store import combined_cycle_write as _combined

                self.assertEqual(commits, 0 if _combined("default") else 1)
                self.assertLessEqual(
                    len(_primary(routed)), _budget(FIRST_LINK_PRIMARY), routed.describe()
                )

    def test_unverified_provider_email_never_links(self) -> None:
        imported = self._imported("unverified-921b@example.invalid")
        client, response, _routed, _key, _ = self._callback(
            "google",
            google_routes(
                uid="g-unv-921b", email="unverified-921b@example.invalid", verified=False
            ),
        )
        self.assertNotIn("_auth_user_id", client.session)
        self.assertFalse(SocialAccount.objects.filter(user=imported).exists())
        imported.refresh_from_db()
        self.assertIsNone(imported.last_login)

    def test_address_claimed_by_another_account_never_links(self) -> None:
        """A used password account holding the address unverified is not taken over."""

        holder = User.objects.create_user(
            username="claimed-921b", email="claimed-921b@example.invalid", password=PASSWORD
        )
        EmailAddress.objects.create(
            user=holder, email="claimed-921b@example.invalid", verified=False, primary=True
        )
        User.objects.filter(pk=holder.pk).update(last_login="2026-01-01T00:00:00Z")
        client, response, _routed, _key, _ = self._callback(
            "google", google_routes(uid="g-clm-921b", email="claimed-921b@example.invalid")
        )
        self.assertNotIn("_auth_user_id", client.session)
        self.assertFalse(SocialAccount.objects.filter(uid="g-clm-921b").exists())
        self.assertEqual(
            User.objects.filter(email__iexact="claimed-921b@example.invalid").count(), 1
        )
        holder.refresh_from_db()
        self.assertTrue(holder.has_usable_password())

    def test_unclaimed_password_signup_is_still_taken_over(self) -> None:
        """The takeover decision reads ``last_login`` before the link stamps it."""

        signup = User.objects.create_user(
            username="unclaimed-921b", email="unclaimed-921b@example.invalid", password=PASSWORD
        )
        EmailAddress.objects.create(
            user=signup, email="unclaimed-921b@example.invalid", verified=False, primary=True
        )
        client, response, _routed, _key, _ = self._callback(
            "google", google_routes(uid="g-unc-921b", email="unclaimed-921b@example.invalid")
        )
        self.assertEqual(response.status_code, 302)
        self.assert_signed_in(client, signup)
        signup.refresh_from_db()
        self.assertFalse(signup.has_usable_password())
        self.assertTrue(
            EmailAddress.objects.get(user=signup, email="unclaimed-921b@example.invalid").verified
        )


@unittest.skipUnless(combined_cycle_write("default"), "data-modifying WITH is PostgreSQL's")
class CombinedWriteOnPostgresTests(_SignInCase):
    """The core-postgres job runs the one-statement write for real."""

    def test_the_session_write_is_one_statement(self) -> None:
        self.assertTrue(combined_cycle_write("default"))


class PasswordFlowPrimaryBudgetTests(TransactionTestCase):
    """Primary SQL round-trip budgets for password signup, confirm-email, and password reset.

    Production runs with an async/deferred job backend (``JOBS_BACKEND = "relay"``)
    and warm per-process operational-setting caches.  Patching
    ``community_base.jobs.dispatch._best_effort_submit`` isolates the request
    thread's own SQL from the test suite's synchronous job runner while still
    verifying that both ``JobIntent`` and ``EmailDelivery`` are durably written.
    """

    def setUp(self) -> None:
        cache.clear()
        caches["management_rate"].clear()
        event_schema_version()

    @staticmethod
    def _warm_runtime_settings() -> None:
        from core.mail_templates import published_version
        from core.runtime_config import get_bool_setting

        for purpose in (
            "account-verify-email",
            "account-already-exists",
            "account-password-reset",
        ):
            published_version(purpose)
        get_bool_setting("relay.transactional_dry_run")
        event_schema_version()
        Client().get("/accounts/signup/")

    def test_password_signup_within_primary_budget(self) -> None:
        from community_base.jobs.models import JobIntent
        from community_base.mail.models import EmailDelivery

        client = Client()
        client.get("/accounts/signup/")
        with (
            patch("community_base.jobs.dispatch._best_effort_submit", return_value=True) as submit,
            _caught_up_routing() as routed,
            count_round_trips() as trips,
        ):
            self._warm_runtime_settings()
            routed.statements.clear()
            trips.statements.clear()
            trips.commits = 0
            response = client.post(
                "/accounts/signup/",
                {
                    "email": "pw-signup-budget@example.invalid",
                    "password1": PASSWORD,
                    "password2": PASSWORD,
                },
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/accounts/confirm-email/")
        self.assertEqual(submit.call_count, 1)

        user = User.objects.get(email="pw-signup-budget@example.invalid")
        address = EmailAddress.objects.get(user=user)
        self.assertFalse(address.verified)
        self.assertTrue(address.primary)
        delivery = EmailDelivery.objects.get(
            recipient_email="pw-signup-budget@example.invalid",
            purpose="account-verify-email",
        )
        self.assertIsNotNone(delivery.job_id)
        self.assertTrue(
            JobIntent.objects.filter(pk=delivery.job_id, handler="cb_mail.deliver").exists()
        )

        primary = _primary(routed)
        # PG: User INSERT + IdentityState INSERT + EmailAddress INSERT +
        #     CTE(JobIntent + EmailDelivery) + Session INSERT = 5 (budget <= 6).
        # SQLite: separate JobIntent + EmailDelivery INSERTs = 6.
        budget = 5 if combined_cycle_write("default") else 6
        self.assertLessEqual(len(primary), budget, routed.describe())
        self.assertEqual(trips.commits, 0, routed.describe())
        self.assertFalse(
            [
                sql
                for sql in primary
                if sql.startswith("SELECT")
                and any(
                    table in sql
                    for table in (
                        '"accounts_user"',
                        '"account_emailaddress"',
                        '"cb_mail_emaildelivery"',
                        '"cb_jobs_jobintent"',
                    )
                )
            ],
            routed.describe(),
        )

    def test_password_signup_existing_email_stays_lean(self) -> None:
        from community_base.mail.models import EmailDelivery

        existing = User.objects.create_user(
            username="existing-budget",
            email="existing-budget@example.invalid",
            password=PASSWORD,
        )
        EmailAddress.objects.create(
            user=existing, email=existing.email, verified=True, primary=True
        )
        client = Client()
        with (
            patch("community_base.jobs.dispatch._best_effort_submit", return_value=True),
            _caught_up_routing() as routed,
        ):
            self._warm_runtime_settings()
            routed.statements.clear()
            response = client.post(
                "/accounts/signup/",
                {
                    "email": "existing-budget@example.invalid",
                    "password1": PASSWORD,
                    "password2": PASSWORD,
                },
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/accounts/confirm-email/")
        self.assertEqual(User.objects.filter(email="existing-budget@example.invalid").count(), 1)
        self.assertTrue(
            EmailDelivery.objects.filter(
                recipient_email="existing-budget@example.invalid",
                purpose="account-already-exists",
            ).exists()
        )
        primary = _primary(routed)
        budget = 2 if combined_cycle_write("default") else 3
        self.assertLessEqual(len(primary), budget, routed.describe())

    def test_confirm_email_same_and_other_browser_within_primary_budget(self) -> None:
        from urllib.parse import urlsplit

        from community_base.mail.models import EmailDelivery

        client = Client()
        client.post(
            "/accounts/signup/",
            {
                "email": "confirm-same@example.invalid",
                "password1": PASSWORD,
                "password2": PASSWORD,
            },
        )
        pre_login_key = client.session.session_key
        delivery = EmailDelivery.objects.get(
            recipient_email="confirm-same@example.invalid",
            purpose="account-verify-email",
        )
        verify_path = urlsplit(delivery.context_data["verify_url"]).path

        with _caught_up_routing() as routed, count_round_trips() as trips:
            self._warm_runtime_settings()
            routed.statements.clear()
            trips.statements.clear()
            trips.commits = 0
            response = client.post(verify_path)

        self.assertEqual(response.status_code, 302)
        user = User.objects.get(email="confirm-same@example.invalid")
        self.assertEqual(int(client.session["_auth_user_id"]), user.pk)
        self.assertNotEqual(client.session.session_key, pre_login_key)
        self.assertFalse(Session.objects.filter(session_key=pre_login_key).exists())
        self.assertTrue(EmailAddress.objects.get(user=user).verified)
        user.refresh_from_db()
        self.assertIsNotNone(user.last_login)

        primary = _primary(routed)
        # PG: session SELECT + EmailAddress UPDATE + 3 signal statements +
        #     1 combined session/UserSession/last_login CTE = 6 (budget <= 7).
        # SQLite splits the session cycle into 4 statements (+3).
        budget = 7 if combined_cycle_write("default") else 10
        self.assertLessEqual(len(primary), budget, routed.describe())
        self.assertFalse(
            [
                sql
                for sql in primary
                if sql.startswith(('SELECT "account_emailaddress"', 'SELECT "accounts_user"'))
            ],
            routed.describe(),
        )
        # The survey certificate queue answers the verified save from one
        # unlocked read; only the course-side signal transaction commits here.
        self.assertEqual(trips.commits, 1, routed.describe())
        survey_statements = [sql for sql in trips.statements if "surveys_surveyresponse" in sql]
        self.assertEqual(len(survey_statements), 1, routed.describe())
        self.assertTrue(
            survey_statements[0].lstrip().upper().startswith("SELECT"), routed.describe()
        )

        # Replay of the same link fails cleanly with 404.
        self.assertEqual(Client().post(verify_path).status_code, 404)

        # Other browser confirm (no session login) spends <= 4 primary statements.
        signup_client = Client()
        signup_client.post(
            "/accounts/signup/",
            {
                "email": "confirm-other@example.invalid",
                "password1": PASSWORD,
                "password2": PASSWORD,
            },
        )
        other_delivery = EmailDelivery.objects.get(
            recipient_email="confirm-other@example.invalid",
            purpose="account-verify-email",
        )
        other_path = urlsplit(other_delivery.context_data["verify_url"]).path
        other_browser = Client()
        with _caught_up_routing() as routed, count_round_trips() as other_trips:
            self._warm_runtime_settings()
            routed.statements.clear()
            other_trips.statements.clear()
            other_trips.commits = 0
            other_resp = other_browser.post(other_path)
        self.assertEqual(other_resp.status_code, 302)
        self.assertNotIn("_auth_user_id", other_browser.session)
        self.assertTrue(EmailAddress.objects.get(email="confirm-other@example.invalid").verified)
        self.assertLessEqual(len(_primary(routed)), 4, routed.describe())
        self.assertEqual(other_trips.commits, 1, routed.describe())

    def test_password_reset_within_primary_budget(self) -> None:
        from community_base.jobs.models import JobIntent
        from community_base.mail.models import EmailDelivery

        user = User.objects.create_user(
            username="reset-budget",
            email="reset-budget@example.invalid",
            password=PASSWORD,
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)

        client = Client()
        client.get("/accounts/password/reset/")
        with (
            patch("community_base.jobs.dispatch._best_effort_submit", return_value=True) as submit,
            _caught_up_routing() as routed,
            count_round_trips() as trips,
        ):
            self._warm_runtime_settings()
            routed.statements.clear()
            trips.statements.clear()
            trips.commits = 0
            response = client.post(
                "/accounts/password/reset/",
                {"email": "reset-budget@example.invalid"},
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/accounts/password/reset/done/")
        self.assertEqual(submit.call_count, 1)
        delivery = EmailDelivery.objects.get(
            recipient_email="reset-budget@example.invalid",
            purpose="account-password-reset",
        )
        self.assertTrue(
            JobIntent.objects.filter(pk=delivery.job_id, handler="cb_mail.deliver").exists()
        )

        primary = _primary(routed)
        # PG: 1 CTE (JobIntent + EmailDelivery). SQLite: 2 INSERTs. Target <= 6.
        budget = 1 if combined_cycle_write("default") else 2
        self.assertLessEqual(len(primary), budget, routed.describe())
        self.assertEqual(trips.commits, 0, routed.describe())
        self.assertFalse(
            [
                sql
                for sql in primary
                if sql.startswith(('SELECT "account_emailaddress"', 'SELECT "accounts_user"'))
            ],
            routed.describe(),
        )

        # Unknown email spends 0 primary statements.
        unknown_client = Client()
        with _caught_up_routing() as routed:
            self._warm_runtime_settings()
            routed.statements.clear()
            unknown_resp = unknown_client.post(
                "/accounts/password/reset/",
                {"email": "unknown-reset-budget@example.invalid"},
            )
        self.assertEqual(unknown_resp.status_code, 302)
        self.assertEqual(_primary(routed), [], routed.describe())


@contextmanager
def _lagging_replica_routing() -> Iterator[_Routed]:
    """Production router when the browser carries a lagging ``_dtc_rw`` cookie."""

    with (
        patch("core.db_router.primary_wal_lsn", return_value="0/1"),
        patch("core.db_router.replica_has_replayed", return_value=False),
        routed_statements() as routed,
    ):
        yield routed


class AccountTogglePrimaryBudgetTests(TransactionTestCase):
    """Primary SQL budgets for POST /accounts/toggle-dark-mode/ and /accounts/settings/toggle/."""

    def setUp(self) -> None:
        cache.clear()
        event_schema_version()

    def test_toggle_routes_registered_for_standby_reads_until_first_write(self) -> None:
        from django.conf import settings

        from accounts.views.account_toggles import STANDBY_SAFE_UNTIL_WRITE_ROUTE_NAMES

        self.assertTrue(
            STANDBY_SAFE_UNTIL_WRITE_ROUTE_NAMES <= set(settings.DB_REPLICA_UNTIL_WRITE_URL_NAMES)
        )

    def test_toggles_update_existing_and_missing_profiles_within_primary_budget(self) -> None:
        from courses.models import LearnerProfile

        user = User.objects.create_user(
            username="toggle-budget",
            email="toggle-budget@example.invalid",
            password=PASSWORD,
        )
        LearnerProfile.objects.create(user=user, dark_mode=False)
        client = Client()
        client.force_login(user)

        # Even when runtime setting caches are cold, event_schema_version warms before writes.
        cache.clear()
        with _caught_up_routing() as routed, count_round_trips() as trips:
            dark_resp = client.post("/accounts/toggle-dark-mode/")
        self.assertEqual(dark_resp.status_code, 200)
        self.assertJSONEqual(dark_resp.content.decode(), {"dark_mode": True})
        self.assertTrue(LearnerProfile.objects.get(user=user).dark_mode)
        self.assertEqual(len(_primary(routed)), 1, routed.describe())
        self.assertEqual(trips.commits, 0, routed.describe())
        self.assertFalse(
            [sql for sql in _primary(routed) if sql.lstrip().upper().startswith("SELECT")],
            routed.describe(),
        )

        with _caught_up_routing() as routed, count_round_trips() as trips:
            toggle_resp = client.post(
                "/accounts/settings/toggle/",
                {"field": "dark_mode", "value": "0"},
            )
        self.assertEqual(toggle_resp.status_code, 200)
        self.assertJSONEqual(
            toggle_resp.content.decode(),
            {"field": "dark_mode", "value": False, "dark_mode": False},
        )
        self.assertFalse(LearnerProfile.objects.get(user=user).dark_mode)
        self.assertEqual(len(_primary(routed)), 1, routed.describe())
        self.assertEqual(trips.commits, 0, routed.describe())

        # Invalid field rejects before touching primary.
        with _caught_up_routing() as routed:
            bad_resp = client.post(
                "/accounts/settings/toggle/",
                {"field": "unknown_field", "value": "1"},
            )
        self.assertEqual(bad_resp.status_code, 400)
        self.assertEqual(_primary(routed), [], routed.describe())

        # Missing LearnerProfile row falls back cleanly on 0-row UPDATE in <= 2 primary statements.
        no_profile = User.objects.create_user(
            username="toggle-noprofile",
            email="toggle-noprofile@example.invalid",
            password=PASSWORD,
        )
        other_client = Client()
        other_client.force_login(no_profile)
        with _caught_up_routing() as routed:
            created_resp = other_client.post("/accounts/toggle-dark-mode/")
        self.assertEqual(created_resp.status_code, 200)
        self.assertJSONEqual(created_resp.content.decode(), {"dark_mode": True})
        self.assertTrue(LearnerProfile.objects.get(user=no_profile).dark_mode)
        self.assertLessEqual(len(_primary(routed)), 2, routed.describe())


class NewsletterConfirmPrimaryBudgetTests(TransactionTestCase):
    """Primary SQL budget for GET /accounts/newsletter/confirm/."""

    def setUp(self) -> None:
        cache.clear()
        event_schema_version()

    def test_newsletter_confirm_coalesces_writes_and_reads_standby_when_lagging(self) -> None:
        from community_base.jobs.models import JobIntent

        from accounts.services.newsletter_consent import confirmation_token
        from accounts.services.newsletter_relay import CHECKED_CONSENT_HANDLER
        from courses.models import CourseRegistration, RegistrationCampaign
        from courses.services.registration_contacts import HANDLER as REG_CONTACTS_HANDLER

        user = User.objects.create_user(
            username="nl-confirm-budget",
            email="nl-confirm-budget@example.invalid",
            newsletter_subscribed=False,
        )
        for idx in range(2):
            campaign = RegistrationCampaign.objects.create(
                slug=f"nl-budget-camp-{idx}",
                title=f"Campaign {idx}",
            )
            CourseRegistration.objects.create(
                campaign=campaign,
                user=user,
                email=user.email,
                email_confirmed=True,
            )

        # Verify cold page-shell reads run inside replica_reads() before the confirm write.
        import core.db_router as db_router
        from core.context_processors import site_context as real_site_context

        cold_shell_on_replica: list[bool] = []

        def _spy_site_context(req: Any) -> dict[str, Any]:
            cold_shell_on_replica.append(
                bool(db_router._use_replica.get()) and not db_router.request_has_written()
            )
            return real_site_context(req)

        with (
            _lagging_replica_routing(),
            patch("core.context_processors.site_context", side_effect=_spy_site_context),
        ):
            bad_client = Client()
            bad_client.cookies["_dtc_rw"] = "0/999"
            self.assertEqual(
                bad_client.get("/accounts/newsletter/confirm/?token=invalid").status_code,
                400,
            )
        self.assertTrue(cold_shell_on_replica and cold_shell_on_replica[0])

        token = confirmation_token(user)
        client = Client()
        client.cookies["_dtc_rw"] = "0/999"

        with (
            patch("community_base.jobs.dispatch._best_effort_submit", return_value=True) as submit,
            _lagging_replica_routing() as routed,
            count_round_trips() as trips,
        ):
            response = client.get(f"/accounts/newsletter/confirm/?token={token}")

        self.assertEqual(response.status_code, 200)
        user.refresh_from_db()
        self.assertTrue(user.newsletter_subscribed)
        self.assertIsNotNone(user.newsletter_consented_at)
        self.assertIsNotNone(user.newsletter_preference_changed_at)
        self.assertEqual(JobIntent.objects.filter(handler=CHECKED_CONSENT_HANDLER).count(), 1)
        self.assertEqual(JobIntent.objects.filter(handler=REG_CONTACTS_HANDLER).count(), 2)
        self.assertEqual(submit.call_count, 3)

        primary = _primary(routed)
        budget = 1 if combined_cycle_write("default") else 2
        self.assertLessEqual(len(primary), budget, routed.describe())
        self.assertEqual(trips.commits, 0, routed.describe())
        self.assertFalse(
            [sql for sql in primary if sql.lstrip().upper().startswith("SELECT")],
            routed.describe(),
        )

        # Replaying an already-confirmed link performs zero primary writes.
        with _lagging_replica_routing() as replay_routed:
            replay = client.get(f"/accounts/newsletter/confirm/?token={token}")
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(_primary(replay_routed), [], replay_routed.describe())


class ReturningOAuthPrimaryBudgetTests(_SignInCase):
    """Returning Google & GitHub OAuth callbacks stay within <= 3 primary SQL."""

    def test_returning_callbacks_read_standby_when_lagging_and_skip_noop_writes(self) -> None:
        from datetime import timedelta

        from allauth.socialaccount.models import SocialApp, SocialToken
        from django.test import override_settings
        from django.utils import timezone

        from accounts.tests.test_imported_account_social_matching import SYNTHETIC_ACCESS_TOKEN

        recent = timezone.now() - timedelta(minutes=5)
        for provider in ("google", "github"):
            with self.subTest(provider=provider):
                email = f"ret-lag-{provider}@example.invalid"
                uid = f"{provider}-lag-uid"
                user = self._imported(email)
                User.objects.filter(pk=user.pk).update(last_login=recent)
                extra_data: dict[str, Any] = (
                    {
                        "id": uid,
                        "email": email,
                        "verified_email": True,
                        "given_name": "Imported",
                        "family_name": "Member",
                    }
                    if provider == "google"
                    else {
                        "id": uid,
                        "login": f"synthetic-{uid}",
                        "name": "Imported Member",
                    }
                )
                account = SocialAccount.objects.create(
                    user=user,
                    provider=provider,
                    uid=uid,
                    extra_data=extra_data,
                )
                app = SocialApp.objects.get(provider=provider)
                SocialToken.objects.create(
                    app=app,
                    account=account,
                    token=SYNTHETIC_ACCESS_TOKEN,
                )

                routes = (
                    google_routes(uid=uid, email=email)
                    if provider == "google"
                    else github_routes(
                        uid=uid,
                        profile_email=None,
                        emails=((email, True, True),),
                    )
                )
                payload = next(iter(routes.values()))
                assert isinstance(payload, dict)
                if provider == "google":
                    payload.update({"nbf": 1, "sid": "s1", "session_state": "st1"})
                else:
                    payload.update({"plan": {"name": "free"}, "two_factor_authentication": True})

                with override_settings(SOCIALACCOUNT_STORE_TOKENS=True):
                    client = Client()
                    state = _start(client, provider)
                    pre_key = client.session.session_key
                    client.cookies["_dtc_rw"] = "0/999"

                    with _lagging_replica_routing() as routed, count_round_trips() as trips:
                        response = _finish(client, provider, state, routes)

                    self.assertEqual(response.status_code, 302)
                    self.assert_signed_in(client, user)
                    self.assert_pre_login_key_is_dead(client, pre_key)
                    lagging_primary = _primary(routed)
                    # Even when _dtc_rw lags (pinning django_session SELECT to primary),
                    # SocialAccount/User/IdentityState/SocialToken stay on standby: <= 2 PG (<= 3!).
                    lagging_budget = 2 if combined_cycle_write("default") else 4
                    self.assertLessEqual(len(lagging_primary), lagging_budget, routed.describe())
                    self.assertEqual(trips.commits, 0, routed.describe())
                    self.assertFalse(
                        [
                            sql
                            for sql in lagging_primary
                            if any(
                                table in sql
                                for table in (
                                    '"socialaccount_socialaccount"',
                                    '"socialaccount_socialtoken"',
                                    '"accounts_user"',
                                    '"accounts_ext_identitystate"',
                                )
                            )
                        ],
                        routed.describe(),
                    )

                    # Caught-up standby + already-signed-in re-auth: <= 1 PG primary SQL (<= 3).
                    signed_in_key = client.session.session_key
                    state_reauth = _start(client, provider)
                    with _caught_up_routing() as re_routed, count_round_trips() as re_trips:
                        re_resp = _finish(client, provider, state_reauth, routes)

                    self.assertEqual(re_resp.status_code, 302)
                    self.assert_signed_in(client, user)
                    self.assert_pre_login_key_is_dead(client, signed_in_key)
                    self.assertFalse(UserSession.objects.filter(session_key=signed_in_key).exists())
                    re_primary = _primary(re_routed)
                    re_budget = 1 if combined_cycle_write("default") else 4
                    self.assertLessEqual(len(re_primary), re_budget, re_routed.describe())
                    self.assertEqual(re_trips.commits, 0, re_routed.describe())

    def test_resolve_durable_user_reads_standby_in_single_query(self) -> None:
        from accounts.identity_resolution import resolve_durable_user, resolve_durable_user_id
        from accounts_ext.models import AccountIdentityAlias

        merged = User.objects.create_user(
            username="merged-src",
            email="merged-src@example.invalid",
            is_active=False,
        )
        survivor = User.objects.create_user(
            username="merged-dst",
            email="merged-dst@example.invalid",
        )
        IdentityState.objects.update_or_create(
            user=survivor,
            defaults={
                "normalized_email": survivor.email,
                "identity_state": IdentityState.States.ACTIVE,
            },
        )
        IdentityState.objects.update_or_create(
            user=merged,
            defaults={
                "normalized_email": merged.email,
                "identity_state": IdentityState.States.ABSORBED,
            },
        )
        AccountIdentityAlias.objects.create(
            source_user_id=merged.pk,
            survivor=survivor,
            source_snapshot_id="snap-budget",
            mapping_checksum="chk-budget",
            review_reference="rev-budget",
        )
        merged.refresh_from_db()

        with _lagging_replica_routing() as routed:
            resolved = resolve_durable_user(merged)
            resolved_id = resolve_durable_user_id(merged.pk)

        assert resolved is not None
        self.assertEqual(resolved.pk, survivor.pk)
        self.assertEqual(resolved_id, survivor.pk)
        self.assertEqual(_primary(routed), [], routed.describe())
        # Unprefetched merged.identity (1) + alias->survivor (1) + id->survivor (1).
        self.assertEqual(len(routed.statements), 3, routed.describe())


class WelcomeLoginConfirmCutTests(TransactionTestCase):
    """Intake 00087aae: welcome, login and newsletter-confirm statement and cache cuts."""

    def setUp(self) -> None:
        cache.clear()
        caches["management_rate"].clear()
        event_schema_version()

    def test_pending_newsletter_choice_is_one_user_and_job_statement(self) -> None:
        from community_base.jobs.models import JobIntent

        from accounts.services.newsletter_consent import (
            CONFIRM_MAIL_HANDLER,
            STATE_PENDING,
            record_signup_email_choice,
        )

        user = User.objects.create_user(
            username="pending-cut", email="pending-cut@example.invalid", password=PASSWORD
        )
        with (
            patch("community_base.jobs.dispatch._best_effort_submit", return_value=True),
            _caught_up_routing() as routed,
            count_round_trips() as trips,
        ):
            state = record_signup_email_choice(
                user, subscribe=True, already_confirmed=False, defer_confirmation_mail=True
            )
        self.assertEqual(state, STATE_PENDING)
        user.refresh_from_db()
        self.assertIsNone(user.newsletter_preference_changed_at)
        self.assertFalse(user.newsletter_subscribed)
        self.assertIsNotNone(user.newsletter_confirmation_sent_at)
        self.assertEqual(
            JobIntent.objects.filter(
                handler=CONFIRM_MAIL_HANDLER, payload__user_id=user.pk
            ).count(),
            1,
        )
        if combined_cycle_write("default"):
            # Was BEGIN, user UPDATE, job INSERT and COMMIT.
            self.assertEqual(len(_primary(routed)), 1, routed.describe())
            self.assertEqual(trips.commits, 0, routed.describe())

    def test_confirm_reads_the_user_and_registrations_in_one_statement(self) -> None:
        from accounts.services.newsletter_consent import confirm_from_token, confirmation_token
        from courses.models import CourseRegistration, RegistrationCampaign

        user = User.objects.create_user(
            username="confirm-cut", email="confirm-cut@example.invalid", newsletter_subscribed=False
        )
        campaign = RegistrationCampaign.objects.create(slug="confirm-cut", title="Confirm cut")
        CourseRegistration.objects.create(
            campaign=campaign, user=user, email=user.email, email_confirmed=True
        )
        with (
            patch("community_base.jobs.dispatch._best_effort_submit", return_value=True),
            _caught_up_routing() as routed,
        ):
            confirmed = confirm_from_token(confirmation_token(user))
        self.assertEqual(confirmed.pk, user.pk)
        if combined_cycle_write("default"):
            # The registration ids ride the user read; the write is one CTE.
            standalone_registration_reads = [
                sql
                for _alias, sql in routed.statements
                if sql.startswith('SELECT "courses_courseregistration"')
            ]
            self.assertEqual(standalone_registration_reads, [], routed.describe())
            self.assertEqual(len(routed.statements), 2, routed.describe())
        user.refresh_from_db()
        self.assertTrue(user.newsletter_subscribed)

    def test_successful_login_does_not_write_the_failed_login_allowance(self) -> None:
        user = User.objects.create_user(
            username="login-cut", email="login-cut@example.invalid", password=PASSWORD
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        writes: list[str] = []
        backend = type(caches["default"])
        original_set = backend.set

        def spy_set(self: Any, key: str, *args: Any, **kwargs: Any) -> Any:
            writes.append(str(key))
            return original_set(self, key, *args, **kwargs)

        client = Client()
        client.get("/accounts/login/")
        with patch.object(backend, "set", spy_set):
            response = client.post("/accounts/login/", {"login": user.email, "password": PASSWORD})
        self.assertEqual(response.status_code, 302)
        self.assertFalse([key for key in writes if "login_failed" in key], writes)

    def test_failed_logins_still_exhaust_the_failed_login_allowance(self) -> None:
        user = User.objects.create_user(
            username="lockout-cut", email="lockout-cut@example.invalid", password=PASSWORD
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        client = Client()
        client.get("/accounts/login/")
        for _ in range(5):
            response = client.post(
                "/accounts/login/", {"login": user.email, "password": "wrong-password"}
            )
            self.assertEqual(response.status_code, 200)
        # The per-address allowance is spent: even the right password is refused.
        refused = client.post("/accounts/login/", {"login": user.email, "password": PASSWORD})
        self.assertEqual(refused.status_code, 200)
        self.assertNotIn("_auth_user_id", client.session)

    def test_welcome_profile_write_reads_public_courses_from_standby(self) -> None:
        """The leaderboard rescan lookup skips the primary (intake 00087aae)."""

        from django.urls import reverse

        user = User.objects.create_user(
            username="welcome-standby-cut",
            email="welcome-standby-cut@example.invalid",
            password=PASSWORD,
        )
        client = Client()
        client.force_login(user)
        profile = {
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
        with _caught_up_routing() as routed:
            response = client.post(reverse("account_welcome"), profile)
        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            [
                sql
                for sql in _primary(routed)
                if "courses_enrollment" in sql and sql.lstrip().upper().startswith("SELECT")
            ],
            routed.describe(),
        )

    def test_pending_newsletter_cte_folds_the_pin_lsn_on_postgres(self) -> None:
        """The pending-newsletter CTE carries its own WAL position (intake 00087aae)."""

        from django.conf import settings
        from django.test import override_settings

        from accounts.services.newsletter_consent import record_signup_email_choice
        from core import db_router

        user = User.objects.create_user(
            username="pending-lsn-cut",
            email="pending-lsn-cut@example.invalid",
            password=PASSWORD,
        )
        # The pin LSN is only captured when a standby is configured, exactly
        # as the read-your-writes middleware requires.
        databases = {**settings.DATABASES, "replica": settings.DATABASES["default"]}
        with override_settings(DATABASES=databases):
            db_router._committed_lsn.set(None)
            with patch("community_base.jobs.dispatch._best_effort_submit", return_value=True):
                record_signup_email_choice(
                    user, subscribe=True, already_confirmed=False, defer_confirmation_mail=True
                )
            if combined_cycle_write("default"):
                folded = db_router._committed_lsn.get()
                self.assertIsNotNone(folded, "the CTE should fold pg_current_wal_insert_lsn()")
                assert folded is not None
                self.assertRegex(folded, r"^[0-9A-F]{1,8}/[0-9A-F]{1,8}$")
            db_router._committed_lsn.set(None)

    def test_confirm_reuses_the_write_lsn_for_the_replay_check(self) -> None:
        """``caught_up_replica_reads`` skips its own LSN query when folded (intake 00087aae)."""

        from core import db_router

        db_router._committed_lsn.set("0/1")
        token_use = db_router._use_replica.set(True)
        token_wrote = db_router._wrote_in_request.set(True)
        try:
            with (
                patch("core.db_router.primary_wal_lsn") as lsn,
                patch("core.db_router.replica_has_replayed", return_value=True),
                db_router.caught_up_replica_reads(),
            ):
                pass
        finally:
            db_router._use_replica.reset(token_use)
            db_router._wrote_in_request.reset(token_wrote)
            db_router._committed_lsn.set(None)
        lsn.assert_not_called()

    def test_successful_login_checks_failed_allowance_in_one_get_many(self) -> None:
        """The pre-auth failed-login read is one ``get_many`` (intake 00087aae).

        Measured floor for a successful sign-in (Redis round trips): the
        ``login`` allowance GET+SET (2), the shared management-rate ``EVAL``
        (1) and this ``get_many`` (1) = 4.  Merging further would drop or
        double-count a limiter, so 4 is the floor that meets the <=3 target
        per the scope amendment.
        """

        from django.core.cache import cache as default_cache

        user = User.objects.create_user(
            username="login-getmany-cut",
            email="login-getmany-cut@example.invalid",
            password=PASSWORD,
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        client = Client()
        client.get("/accounts/login/")
        real_get_many = default_cache.get_many
        calls: list[list[str]] = []

        def spy_get_many(keys, *args, **kwargs):
            calls.append([str(key) for key in keys])
            return real_get_many(keys, *args, **kwargs)

        with patch.object(default_cache, "get_many", spy_get_many):
            response = client.post("/accounts/login/", {"login": user.email, "password": PASSWORD})
        self.assertEqual(response.status_code, 302)
        login_failed_batches = [
            keys for keys in calls if any("login_failed" in key for key in keys)
        ]
        self.assertEqual(len(login_failed_batches), 1, calls)
        self.assertEqual(len(login_failed_batches[0]), 2, login_failed_batches)
