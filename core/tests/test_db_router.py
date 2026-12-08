"""Tests for the read-replica router and read-your-own-writes middleware."""

from __future__ import annotations

import functools
import json
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

from django.db import connections
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

from core.db_router import (
    READ_YOUR_OWN_WRITES_COOKIE,
    PrimaryReplicaRouter,
    ReadReplicaMiddleware,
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
        """A rejected POST (e.g. a 400 timezone update) has no write to read back.

        Pinning it sent the visitor's next page views to the remote primary
        for 5 s (intake fd400b73).
        """

        observed: list[str] = []

        def view(_request):
            observed.append(self.router.db_for_read(object))
            _execute_on_primary('SELECT "id" FROM "django_session" LIMIT 21')
            return HttpResponse("bad", status=400)

        middleware = ReadReplicaMiddleware(view)
        with override_settings(DATABASES=_databases_with_replica()):
            response = middleware(self.factory.post("/accounts/settings/timezone/"))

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
            {"dbs": ["default"], "replica_host": None, "routers": []},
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
