"""Tests for the read-replica router and read-your-own-writes middleware."""

from __future__ import annotations

import json
import subprocess
import sys
from types import SimpleNamespace

from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

from core.db_router import (
    READ_YOUR_OWN_WRITES_COOKIE,
    PrimaryReplicaRouter,
    ReadReplicaMiddleware,
    replica_reads,
)
from core.tests.test_settings import sealed_deployed_environment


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
            observed.append(self.router.db_for_read(object))
            return HttpResponse("ok")

        middleware = ReadReplicaMiddleware(view)
        request = self.factory.get("/")
        with override_settings(DATABASES=_databases_with_replica()):
            response = middleware(request)

        self.assertEqual(observed, ["replica", "default", "default"])
        self.assertIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)
        self.assertEqual(response.cookies[READ_YOUR_OWN_WRITES_COOKIE].value, "1")

    def test_post_routes_to_primary_and_sets_cookie(self) -> None:
        observed: list[str] = []

        def view(_request):
            observed.append(self.router.db_for_read(object))
            return HttpResponse("ok")

        middleware = ReadReplicaMiddleware(view)
        request = self.factory.post("/submit/")
        with override_settings(DATABASES=_databases_with_replica()):
            response = middleware(request)

        self.assertEqual(observed, ["default"])
        self.assertIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)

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
        self.assertIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)

    def test_replica_reads_is_inert_after_a_write(self) -> None:
        observed: list[str] = []

        def view(_request):
            self.router.db_for_write(object)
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
