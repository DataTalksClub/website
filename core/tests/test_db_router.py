"""Tests for the read-replica router and read-your-own-writes middleware."""

from __future__ import annotations

import functools
import json
import subprocess
import sys
from types import SimpleNamespace
from typing import Any
from unittest import mock

from django.db import connections
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

from core import db_router
from core.db_router import (
    READ_YOUR_OWN_WRITES_COOKIE,
    PrimaryReplicaRouter,
    ReadReplicaMiddleware,
    caught_up_replica_reads,
    replica_reads,
)
from core.tests.test_settings import sealed_deployed_environment


def _execute_on_primary(sql: str) -> None:
    """Run ``sql`` through ``default``'s execute wrappers, as a cursor would."""

    def executor(sql: str, params: Any, many: bool, context: Any) -> None:
        return None

    for wrapper in reversed(connections["default"].execute_wrappers):
        executor = functools.partial(wrapper, executor)
    executor(sql, None, False, {})


def _databases_with_replica() -> dict[str, dict[str, str]]:
    return {
        "default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"},
        "replica": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"},
    }


HOMEWORK_STEP_PATH = "/courses/llm-zoomcamp/2026/homework/hw1/question-1"


class PrimaryReplicaRouterTests(SimpleTestCase):
    def setUp(self) -> None:
        self.factory = RequestFactory()
        self.router = PrimaryReplicaRouter()

    def test_outside_request_defaults_to_primary(self) -> None:
        with override_settings(DATABASES=_databases_with_replica()):
            self.assertEqual(self.router.db_for_read(object), "default")
            self.assertEqual(self.router.db_for_write(object), "default")

    def test_safe_get_routes_reads_to_replica_without_setting_cookie(self) -> None:
        observed: list[str] = []

        def view(_request):
            observed.append(self.router.db_for_read(object))
            return HttpResponse("ok")

        middleware = ReadReplicaMiddleware(view)
        request = self.factory.get("/")
        with override_settings(DATABASES=_databases_with_replica()):
            response = middleware(request)

        self.assertEqual(observed, ["replica"])
        self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)

    def test_write_during_get_pins_rest_of_request_and_sets_cookie(self) -> None:
        observed: list[str] = []

        def view(_request):
            observed.append(self.router.db_for_read(object))
            observed.append(self.router.db_for_write(object))
            _execute_on_primary('INSERT INTO "homework_steps_homeworkdraft" VALUES (1)')
            observed.append(self.router.db_for_read(object))
            return HttpResponse("ok")

        middleware = ReadReplicaMiddleware(view)
        request = self.factory.get("/")
        with override_settings(DATABASES=_databases_with_replica()):
            response = middleware(request)

        self.assertEqual(observed, ["replica", "default", "default"])
        self.assertIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)
        self.assertEqual(response.cookies[READ_YOUR_OWN_WRITES_COOKIE].value, "1")

    def test_get_or_create_lookup_that_finds_a_row_keeps_replica_and_no_cookie(self) -> None:
        """``get_or_create`` asks for the write alias for its lookup; no write ran."""

        observed: list[str] = []

        def view(_request):
            observed.append(self.router.db_for_write(object))
            _execute_on_primary('SELECT "id" FROM "homework_steps_homeworkdraft" LIMIT 21')
            _execute_on_primary('SAVEPOINT "s1"')
            _execute_on_primary('RELEASE SAVEPOINT "s1"')
            observed.append(self.router.db_for_read(object))
            return HttpResponse("ok")

        middleware = ReadReplicaMiddleware(view)
        with override_settings(DATABASES=_databases_with_replica()):
            response = middleware(self.factory.get("/"))

        self.assertEqual(observed, ["default", "replica"])
        self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)

    def test_any_data_changing_statement_pins_primary(self) -> None:
        for sql in (
            'UPDATE "x" SET "a" = 1',
            '  delete from "x"',
            'INSERT INTO "x" VALUES (1)',
            'WITH t AS (DELETE FROM "x" RETURNING 1) SELECT 1',
        ):
            with self.subTest(sql=sql):
                observed: list[str] = []

                def view(_request, sql=sql, observed=observed):
                    _execute_on_primary(sql)
                    observed.append(self.router.db_for_read(object))
                    return HttpResponse("ok")

                with override_settings(DATABASES=_databases_with_replica()):
                    response = ReadReplicaMiddleware(view)(self.factory.get("/"))

                self.assertEqual(observed, ["default"])
                self.assertIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)

    def test_execute_wrapper_is_removed_after_the_request(self) -> None:
        before = list(connections["default"].execute_wrappers)
        with override_settings(DATABASES=_databases_with_replica()):
            ReadReplicaMiddleware(lambda _request: HttpResponse("ok"))(self.factory.get("/"))
        self.assertEqual(connections["default"].execute_wrappers, before)

    def test_parenthesised_union_read_is_not_a_write(self) -> None:
        """PostgreSQL wraps UNION parts in parentheses; that read must not pin (921b7eb3)."""

        for sql in (
            '(SELECT "a"."id" FROM "a" WHERE x) UNION (SELECT "b"."id" FROM "b")',
            " ( SELECT 1",
            "SELECT 1",
        ):
            self.assertFalse(db_router._is_write_sql(sql), sql)
        for sql in (
            'INSERT INTO "a" VALUES (1)',
            'UPDATE "a" SET x = 1',
            'DELETE FROM "a"',
            'WITH retired AS (DELETE FROM "a") INSERT INTO "a" VALUES (1)',
        ):
            self.assertTrue(db_router._is_write_sql(sql), sql)

    def test_post_that_writes_routes_to_primary_and_sets_cookie(self) -> None:
        observed: list[str] = []

        def view(_request):
            observed.append(self.router.db_for_read(object))
            _execute_on_primary('UPDATE "accounts_user" SET "preferred_timezone" = %s')
            return HttpResponse("ok")

        middleware = ReadReplicaMiddleware(view)
        request = self.factory.post("/submit/")
        with override_settings(DATABASES=_databases_with_replica()):
            response = middleware(request)

        self.assertEqual(observed, ["default"])
        self.assertIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)

    def test_post_that_writes_nothing_reads_primary_but_does_not_pin(self) -> None:
        """A rejected POST (e.g. a 400 form) has no write to read back.

        Pinning it sent the visitor's next page views to the remote primary
        for 5 s (intake fd400b73).  The timezone update and the account
        settings POST, the original examples, now read the standby until they
        write (``DB_REPLICA_UNTIL_WRITE_URL_NAMES``, intakes 3503a4c2 and
        speed/accounts-auth-posts), so the case is held by a route outside
        that set, which still reads the primary.
        """

        observed: list[str] = []

        def view(_request):
            observed.append(self.router.db_for_read(object))
            _execute_on_primary('SELECT "id" FROM "django_session" LIMIT 21')
            return HttpResponse("bad", status=400)

        middleware = ReadReplicaMiddleware(view)
        with override_settings(DATABASES=_databases_with_replica()):
            response = middleware(self.factory.post("/submit/"))

        self.assertEqual(observed, ["default"])
        self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)

    def test_get_with_recent_write_cookie_routes_to_primary(self) -> None:
        observed: list[str] = []

        def view(_request):
            observed.append(self.router.db_for_read(object))
            return HttpResponse("ok")

        middleware = ReadReplicaMiddleware(view)
        request = self.factory.get("/", HTTP_COOKIE=f"{READ_YOUR_OWN_WRITES_COOKIE}=1")
        with override_settings(DATABASES=_databases_with_replica()):
            response = middleware(request)

        self.assertEqual(observed, ["default"])
        self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)

    def _route_with_cookie(
        self, value: str, *, replayed: bool | None
    ) -> tuple[list[str], list[str]]:
        observed: list[str] = []

        def view(_request):
            observed.append(self.router.db_for_read(object))
            return HttpResponse("ok")

        asked: list[str] = []

        def fake_replayed(lsn: str) -> bool:
            asked.append(lsn)
            assert replayed is not None
            return replayed

        request = self.factory.get("/", HTTP_COOKIE=f"{READ_YOUR_OWN_WRITES_COOKIE}={value}")
        with (
            override_settings(DATABASES=_databases_with_replica()),
            mock.patch.object(db_router, "replica_has_replayed", side_effect=fake_replayed),
        ):
            ReadReplicaMiddleware(view)(request)
        return observed, asked

    def test_get_with_position_cookie_reads_replica_once_it_has_replayed(self) -> None:
        observed, asked = self._route_with_cookie("16-B374D848", replayed=True)

        self.assertEqual(asked, ["16/B374D848"])
        self.assertEqual(observed, ["replica"])

    def test_get_with_position_cookie_stays_on_primary_while_replica_lags(self) -> None:
        observed, asked = self._route_with_cookie("16-B374D848", replayed=False)

        self.assertEqual(asked, ["16/B374D848"])
        self.assertEqual(observed, ["default"])

    def test_plain_pin_cookie_skips_the_replica_check(self) -> None:
        observed, asked = self._route_with_cookie("1", replayed=None)

        self.assertEqual(asked, [])
        self.assertEqual(observed, ["default"])

    def test_post_with_position_cookie_skips_the_replica_check(self) -> None:
        asked: list[str] = []
        request = self.factory.post(
            "/submit/", HTTP_COOKIE=f"{READ_YOUR_OWN_WRITES_COOKIE}=16-B374D848"
        )
        with (
            override_settings(DATABASES=_databases_with_replica()),
            mock.patch.object(db_router, "replica_has_replayed", side_effect=asked.append),
            mock.patch.object(db_router, "primary_wal_lsn", return_value=None),
        ):
            ReadReplicaMiddleware(lambda _request: HttpResponse("ok"))(request)

        self.assertEqual(asked, [])

    def test_homework_step_post_reads_replica_until_its_first_write(self) -> None:
        observed: list[str] = []

        def view(_request):
            observed.append(self.router.db_for_read(object))
            _execute_on_primary('UPDATE "cb_homework_steps_homeworkdraft" SET "revision" = 2')
            observed.append(self.router.db_for_read(object))
            return HttpResponse("", status=302)

        with (
            override_settings(DATABASES=_databases_with_replica()),
            mock.patch.object(db_router, "primary_wal_lsn", return_value="16/B374D848"),
        ):
            response = ReadReplicaMiddleware(view)(self.factory.post(HOMEWORK_STEP_PATH))

        self.assertEqual(observed, ["replica", "default"])
        self.assertEqual(response.cookies[READ_YOUR_OWN_WRITES_COOKIE].value, "16-B374D848")

    def test_auth_posts_read_replica_until_their_first_write(self) -> None:
        """The password sign-in and settings POSTs read the standby first.

        Both read the session, the member and (for settings) the profile row
        before their first write (speed/accounts-auth-posts); a first write
        moves the rest of the request to the primary and pins the visitor.
        """

        for path in ("/accounts/login/", "/accounts/settings/"):
            with self.subTest(path=path):
                observed: list[str] = []

                def view(_request, observed=observed):
                    observed.append(self.router.db_for_read(object))
                    _execute_on_primary('UPDATE "accounts_user" SET "preferred_timezone" = %s')
                    observed.append(self.router.db_for_read(object))
                    return HttpResponse("", status=302)

                with (
                    override_settings(DATABASES=_databases_with_replica()),
                    mock.patch.object(db_router, "primary_wal_lsn", return_value="16/B374D848"),
                ):
                    response = ReadReplicaMiddleware(view)(self.factory.post(path))

                self.assertEqual(observed, ["replica", "default"])
                self.assertEqual(response.cookies[READ_YOUR_OWN_WRITES_COOKIE].value, "16-B374D848")

    def test_slack_access_posts_read_replica_until_their_first_write(self) -> None:
        """Private Slack access POST routes read the standby before their first primary write."""
        from django.conf import settings

        from slack_access.views import STANDBY_SAFE_UNTIL_WRITE_ROUTE_NAMES

        self.assertTrue(
            STANDBY_SAFE_UNTIL_WRITE_ROUTE_NAMES <= settings.DB_REPLICA_UNTIL_WRITE_URL_NAMES
        )
        for path in (
            "/community/slack/",
            "/community/slack/vouch/00000000-0000-0000-0000-000000000001/",
            "/community/slack/redeem/sample-token/",
            "/community/slack/invite/",
        ):
            with self.subTest(path=path):
                observed: list[str] = []

                def view(_request, observed=observed):
                    observed.append(self.router.db_for_read(object))
                    _execute_on_primary(
                        'UPDATE "slack_access_application" SET "redirect_digest" = %s'
                    )
                    observed.append(self.router.db_for_read(object))
                    return HttpResponse("", status=302)

                with (
                    override_settings(DATABASES=_databases_with_replica()),
                    mock.patch.object(db_router, "primary_wal_lsn", return_value="16/B374D848"),
                ):
                    response = ReadReplicaMiddleware(view)(self.factory.post(path))

                self.assertEqual(observed, ["replica", "default"])
                self.assertEqual(response.cookies[READ_YOUR_OWN_WRITES_COOKIE].value, "16-B374D848")

    def test_homework_step_post_after_a_write_waits_for_the_standby(self) -> None:
        for cookie, replayed, expected in (
            ("16-B374D848", True, ["replica"]),
            ("16-B374D848", False, ["default"]),
            ("1", None, ["default"]),
        ):
            with self.subTest(cookie=cookie, replayed=replayed):
                observed: list[str] = []

                def view(_request, observed=observed):
                    observed.append(self.router.db_for_read(object))
                    return HttpResponse("ok")

                request = self.factory.post(
                    HOMEWORK_STEP_PATH, HTTP_COOKIE=f"{READ_YOUR_OWN_WRITES_COOKIE}={cookie}"
                )
                with (
                    override_settings(DATABASES=_databases_with_replica()),
                    mock.patch.object(db_router, "replica_has_replayed", return_value=replayed),
                    mock.patch.object(db_router, "primary_wal_lsn", return_value=None),
                ):
                    ReadReplicaMiddleware(view)(request)

                self.assertEqual(observed, expected)

    def test_other_posts_stay_on_primary(self) -> None:
        for path in (
            "/courses/llm-zoomcamp/2026/project/final-project",
            "/no/such/route/at/all/here/x",
        ):
            with self.subTest(path=path):
                observed: list[str] = []

                def view(_request, observed=observed):
                    observed.append(self.router.db_for_read(object))
                    return HttpResponse("ok")

                with (
                    override_settings(DATABASES=_databases_with_replica()),
                    mock.patch.object(db_router, "primary_wal_lsn", return_value=None),
                ):
                    ReadReplicaMiddleware(view)(self.factory.post(path))

                self.assertEqual(observed, ["default"])

    def test_write_sets_cookie_to_primary_position_after_the_view(self) -> None:
        events: list[str] = []

        def view(_request):
            _execute_on_primary('UPDATE "x" SET "a" = 1')
            events.append("view")
            return HttpResponse("ok")

        def fake_lsn() -> str:
            events.append("lsn")
            return "16/B374D848"

        with (
            override_settings(DATABASES=_databases_with_replica()),
            mock.patch.object(db_router, "primary_wal_lsn", side_effect=fake_lsn),
        ):
            response = ReadReplicaMiddleware(view)(self.factory.get("/"))

        self.assertEqual(events, ["view", "lsn"])
        morsel = response.cookies[READ_YOUR_OWN_WRITES_COOKIE]
        self.assertEqual(morsel.value, "16-B374D848")
        # A plain cookie value: no quoting on the wire.
        self.assertIn(f"{READ_YOUR_OWN_WRITES_COOKIE}=16-B374D848;", morsel.OutputString())

    def _caught_up_run(self, view_body, *, replayed=True, lsns=("16/B374D848",), cookie=None):
        """Run a GET whose view writes, then reads inside ``caught_up_replica_reads``."""

        observed: list[str] = []
        calls: list[str] = []
        lsn_values = iter(lsns)

        def fake_lsn() -> str | None:
            calls.append("lsn")
            return next(lsn_values, None)

        def fake_replayed(lsn: str) -> bool:
            calls.append(f"replayed:{lsn}")
            return replayed

        def view(_request):
            _execute_on_primary('UPDATE "courses_courseregistration" SET "a" = 1')
            observed.append(self.router.db_for_read(object))
            with caught_up_replica_reads():
                view_body(observed)
            observed.append(self.router.db_for_read(object))
            return HttpResponse("ok")

        request = self.factory.get("/")
        if cookie:
            request.COOKIES[READ_YOUR_OWN_WRITES_COOKIE] = cookie
        with (
            override_settings(DATABASES=_databases_with_replica()),
            mock.patch.object(db_router, "primary_wal_lsn", side_effect=fake_lsn),
            mock.patch.object(db_router, "replica_has_replayed", side_effect=fake_replayed),
        ):
            response = ReadReplicaMiddleware(view)(request)
        return observed, calls, response

    def test_caught_up_reads_use_the_replica_and_reuse_the_position(self) -> None:
        observed, calls, response = self._caught_up_run(
            lambda seen: seen.append(self.router.db_for_read(object))
        )
        # Primary right after the write, the standby inside the block once it
        # has replayed the commit, the primary again after the block.
        self.assertEqual(observed, ["default", "replica", "default"])
        # One position read: the cookie reuses it.
        self.assertEqual(calls, ["lsn", "replayed:16/B374D848"])
        self.assertEqual(response.cookies[READ_YOUR_OWN_WRITES_COOKIE].value, "16-B374D848")

    def test_caught_up_reads_stay_on_primary_while_the_standby_lags(self) -> None:
        observed, calls, response = self._caught_up_run(
            lambda seen: seen.append(self.router.db_for_read(object)),
            replayed=False,
            lsns=("16/B374D848", "16/B374D900"),
        )
        self.assertEqual(observed, ["default", "default", "default"])
        self.assertEqual(calls, ["lsn", "replayed:16/B374D848", "lsn"])
        self.assertEqual(response.cookies[READ_YOUR_OWN_WRITES_COOKIE].value, "16-B374D900")

    def test_write_inside_caught_up_block_returns_reads_and_cookie_to_primary(self) -> None:
        def body(seen: list[str]) -> None:
            seen.append(self.router.db_for_read(object))
            _execute_on_primary('INSERT INTO "x" VALUES (1)')
            seen.append(self.router.db_for_read(object))

        observed, calls, response = self._caught_up_run(body, lsns=("16/B374D848", "16/B374DA00"))
        self.assertEqual(observed, ["default", "replica", "default", "default"])
        # The earlier position cannot vouch for the later write.
        self.assertEqual(calls, ["lsn", "replayed:16/B374D848", "lsn"])
        self.assertEqual(response.cookies[READ_YOUR_OWN_WRITES_COOKIE].value, "16-B374DA00")

    def test_caught_up_reads_are_inert_without_a_write_or_when_pinned(self) -> None:
        observed: list[str] = []

        def view(_request):
            with caught_up_replica_reads():
                observed.append(self.router.db_for_read(object))
            return HttpResponse("ok")

        with (
            override_settings(DATABASES=_databases_with_replica()),
            mock.patch.object(db_router, "primary_wal_lsn") as lsn,
        ):
            ReadReplicaMiddleware(view)(self.factory.get("/"))
            pinned = self.factory.get("/")
            pinned.COOKIES[READ_YOUR_OWN_WRITES_COOKIE] = "1"
            ReadReplicaMiddleware(view)(pinned)
            ReadReplicaMiddleware(view)(self.factory.post("/"))
        # No write: the standby as usual; pinned GET and POST: the primary.
        self.assertEqual(observed, ["replica", "default", "default"])
        lsn.assert_not_called()

    def test_position_helpers_refuse_to_vouch_without_postgresql(self) -> None:
        with mock.patch.object(db_router, "connections") as fake:
            fake.__getitem__.return_value.vendor = "sqlite"
            with override_settings(DATABASES=_databases_with_replica()):
                self.assertIsNone(db_router.primary_wal_lsn())
                self.assertFalse(db_router.replica_has_replayed("16/B374D848"))
            fake.__getitem__.return_value.cursor.assert_not_called()

    def test_replica_check_rejects_malformed_positions_without_a_query(self) -> None:
        with (
            mock.patch.object(db_router, "_postgres", return_value=True),
            mock.patch.object(db_router, "connections") as fake,
        ):
            for value in ("", "1/", "x/1", "1/2;drop", "123456789/1"):
                with self.subTest(value=value):
                    self.assertFalse(db_router.replica_has_replayed(value))
        fake.__getitem__.assert_not_called()

    def test_replica_check_asks_the_standby_with_a_bound_parameter(self) -> None:
        with (
            mock.patch.object(db_router, "_postgres", return_value=True),
            mock.patch.object(db_router, "connections") as fake,
        ):
            cursor = fake.__getitem__.return_value.cursor.return_value.__enter__.return_value
            cursor.fetchone.return_value = (True,)
            self.assertTrue(db_router.replica_has_replayed("16/B374D848"))
            cursor.fetchone.return_value = (None,)  # not a standby
            self.assertFalse(db_router.replica_has_replayed("16/B374D848"))
            cursor.execute.side_effect = RuntimeError("standby down")
            self.assertFalse(db_router.replica_has_replayed("16/B374D848"))
        fake.__getitem__.assert_called_with("replica")
        self.assertEqual(cursor.execute.call_args.args[1], ["16/B374D848"])

    def test_waiting_replica_check_polls_in_one_standby_statement(self) -> None:
        # Production replay lag (intake 61a4d1af): p50 9 ms, p95 104 ms.  The
        # wait polls every few ms inside one statement, so a caught-up
        # standby answers at once and a slow one is waited for only as long
        # as replay takes, within the bound.
        with (
            mock.patch.object(db_router, "_postgres", return_value=True),
            mock.patch.object(db_router, "connections") as fake,
        ):
            cursor = fake.__getitem__.return_value.cursor.return_value.__enter__.return_value
            cursor.fetchone.return_value = (True,)
            self.assertTrue(
                db_router.replica_has_replayed(
                    "16/B374D848", wait_seconds=db_router._COURSE_FAMILY_REPLAY_GRACE_SECONDS
                )
            )
        cursor.execute.assert_called_once()
        sql, params = cursor.execute.call_args.args
        self.assertIn("WITH RECURSIVE", sql)
        # The sleep names the iteration, or PostgreSQL reuses one sleep.
        self.assertIn("pg_sleep(%s::float8 + 0 * replay.n)", sql)
        self.assertEqual(
            params,
            ["16/B374D848", "16/B374D848", db_router._REPLAY_POLL_SECONDS, 30],
        )
        self.assertGreaterEqual(db_router._COURSE_FAMILY_REPLAY_GRACE_SECONDS, 0.105)

    def test_primary_position_is_read_only_outside_a_transaction(self) -> None:
        with (
            mock.patch.object(db_router, "_postgres", return_value=True),
            mock.patch.object(db_router, "connections") as fake,
        ):
            primary = fake.__getitem__.return_value
            cursor = primary.cursor.return_value.__enter__.return_value
            cursor.fetchone.return_value = ("16/b374d848",)
            primary.in_atomic_block = True
            self.assertIsNone(db_router.primary_wal_lsn())
            primary.cursor.assert_not_called()
            primary.in_atomic_block = False
            self.assertEqual(db_router.primary_wal_lsn(), "16/B374D848")
            cursor.execute.side_effect = RuntimeError("primary down")
            self.assertIsNone(db_router.primary_wal_lsn())

    def test_noop_when_replica_not_configured(self) -> None:
        observed: list[str] = []

        def view(_request):
            observed.append(self.router.db_for_read(object))
            return HttpResponse("ok")

        middleware = ReadReplicaMiddleware(view)
        request = self.factory.post("/submit/")
        response = middleware(request)

        self.assertEqual(observed, ["default"])
        self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)

    def test_replica_reads_serves_config_reads_from_replica_on_post(self) -> None:
        observed: list[str] = []

        def view(_request):
            observed.append(self.router.db_for_read(object))
            with replica_reads():
                observed.append(self.router.db_for_read(object))
            observed.append(self.router.db_for_read(object))
            return HttpResponse("ok")

        middleware = ReadReplicaMiddleware(view)
        with override_settings(DATABASES=_databases_with_replica()):
            response = middleware(self.factory.post("/submit/"))

        self.assertEqual(observed, ["default", "replica", "default"])
        self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)

    def test_replica_reads_is_inert_after_a_write(self) -> None:
        observed: list[str] = []

        def view(_request):
            _execute_on_primary('UPDATE "x" SET "a" = 1')
            with replica_reads():
                observed.append(self.router.db_for_read(object))
            return HttpResponse("ok")

        middleware = ReadReplicaMiddleware(view)
        with override_settings(DATABASES=_databases_with_replica()):
            middleware(self.factory.post("/submit/"))

        self.assertEqual(observed, ["default"])

    def test_replica_reads_is_inert_without_a_replica(self) -> None:
        observed: list[str] = []

        def view(_request):
            with replica_reads():
                observed.append(self.router.db_for_read(object))
            return HttpResponse("ok")

        ReadReplicaMiddleware(view)(self.factory.post("/submit/"))

        self.assertEqual(observed, ["default"])

    def test_allow_relation_and_allow_migrate(self) -> None:
        obj_default = SimpleNamespace(_state=SimpleNamespace(db="default"))
        obj_replica = SimpleNamespace(_state=SimpleNamespace(db="replica"))
        obj_other = SimpleNamespace(_state=SimpleNamespace(db="other"))

        self.assertTrue(self.router.allow_relation(obj_default, obj_replica))
        self.assertIsNone(self.router.allow_relation(obj_default, obj_other))
        self.assertTrue(self.router.allow_migrate("default", "courses"))
        self.assertFalse(self.router.allow_migrate("replica", "courses"))

    def test_production_settings_configures_replica_only_when_env_set(self) -> None:
        base_env = {
            **sealed_deployed_environment(),
            "DTC_ENVIRONMENT": "production",
            "DJANGO_SECRET_KEY": "aB3$kL9!mP2@qR7#xV5&zN8*wC4^yT1+jH6_extra_entropy_for_prod",
            "DJANGO_ALLOWED_HOSTS": "datatalks.club",
            "DJANGO_CSRF_TRUSTED_ORIGINS": "https://datatalks.club",
            "DATABASE_URL": "postgresql://u:p@primary.invalid:5432/website",
        }
        probe = (
            "import json, website.settings.production as p; "
            "print(json.dumps({'dbs': sorted(p.DATABASES), "
            "'replica_host': p.DATABASES.get('replica', {}).get('HOST'), "
            "'routers': getattr(p, 'DATABASE_ROUTERS', [])}))"
        )

        without_replica = subprocess.run(
            [sys.executable, "-c", probe],
            env=base_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(
            json.loads(without_replica.stdout),
            {
                "dbs": ["default"],
                "replica_host": None,
                "routers": ["core.db_router.PrimaryReplicaRouter"],
            },
        )

        with_replica = subprocess.run(
            [sys.executable, "-c", probe],
            env={
                **base_env,
                "READ_DATABASE_URL": "postgresql://u:p@pg-standby-shared:5432/website",
            },
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(
            json.loads(with_replica.stdout),
            {
                "dbs": ["default", "replica"],
                "replica_host": "pg-standby-shared",
                "routers": ["core.db_router.PrimaryReplicaRouter"],
            },
        )

        pooled_probe = (
            "import json, website.settings.production as p; r = p.DATABASES['replica']; "
            "print(json.dumps({'name': r['NAME'], 'host': r['HOST'], "
            "'cursors': r.get('DISABLE_SERVER_SIDE_CURSORS'), 'age': r['CONN_MAX_AGE'], "
            "'checks': r['CONN_HEALTH_CHECKS'], 'options': 'options' in r['OPTIONS'], "
            "'default_options': 'options' in p.DATABASES['default']['OPTIONS']}))"
        )
        pooled = subprocess.run(
            [sys.executable, "-c", pooled_probe],
            env={
                **base_env,
                "READ_DATABASE_URL": (
                    "postgresql://u:p@website-pgbouncer-prod:6432/website_replica"
                ),
                "READ_DATABASE_POOL_MODE": "transaction",
            },
            capture_output=True,
            text=True,
            check=True,
        )
        # Reads behind the PgBouncer read alias (intake 2c77c9e3); the primary
        # URL keeps its own DATABASE_POOL_MODE (direct here).
        self.assertEqual(
            json.loads(pooled.stdout),
            {
                "name": "website_replica",
                "host": "website-pgbouncer-prod",
                "cursors": True,
                "age": 600,
                "checks": True,
                "options": False,
                "default_options": True,
            },
        )


class WaitForReplicaReplayTests(SimpleTestCase):
    def test_without_a_standby_position_it_returns_at_once(self) -> None:
        with (
            mock.patch.object(db_router, "primary_wal_lsn", return_value=None),
            mock.patch.object(db_router, "replica_has_replayed") as replayed,
        ):
            self.assertFalse(db_router.wait_for_replica_replay())
        replayed.assert_not_called()

    def test_it_polls_until_the_standby_has_replayed(self) -> None:
        answers = iter([False, False, True])
        with (
            mock.patch.object(db_router, "primary_wal_lsn", return_value="0/16B3748"),
            mock.patch.object(
                db_router, "replica_has_replayed", side_effect=lambda _lsn: next(answers)
            ) as replayed,
            mock.patch.object(db_router.time, "sleep") as sleep,
        ):
            self.assertTrue(db_router.wait_for_replica_replay())
        self.assertEqual(replayed.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_a_lagging_standby_bounds_the_wait(self) -> None:
        with (
            mock.patch.object(db_router, "primary_wal_lsn", return_value="0/16B3748"),
            mock.patch.object(db_router, "replica_has_replayed", return_value=False),
            mock.patch.object(db_router.time, "sleep"),
            mock.patch.object(db_router.time, "monotonic", side_effect=[0.0, 0.5, 1.5, 2.5]),
        ):
            self.assertTrue(db_router.wait_for_replica_replay(max_seconds=2.0))
