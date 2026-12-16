"""Gunicorn must fork an import-only Django application, including on recycle."""

import importlib.util
import os
import secrets
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from core.tests.test_settings import SEALED_RUNTIME_IDENTITY

ROOT = Path(__file__).resolve().parents[2]


def _config():
    spec = importlib.util.spec_from_file_location("preload_config", ROOT / "gunicorn.conf.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GunicornPreloadTests(SimpleTestCase):
    def setUp(self):
        self.server = SimpleNamespace(cfg=SimpleNamespace(preload_app=True))

    def test_fork_spacing_only_delays_bursts(self):
        config = _config()
        self.server.cfg.preload_app = False
        with (
            patch.dict(os.environ, GUNICORN_FORK_GAP_MS="400"),
            patch.object(config.random, "uniform", return_value=1.25),
            patch.object(config.time, "monotonic", side_effect=[10, 10.25, 10.5, 20, 20]),
            patch.object(config.time, "sleep") as sleep,
        ):
            config.pre_fork(self.server, None)
            sleep.assert_not_called()
            config.pre_fork(self.server, None)
            sleep.assert_called_once_with(0.25)
            config.pre_fork(self.server, None)
            sleep.assert_called_once()

    def test_preload_defaults_on_and_has_a_master_restart_rollback(self):
        with patch.dict(os.environ):
            os.environ.pop("GUNICORN_PRELOAD_APP", None)
            self.assertTrue(_config().preload_app)
            for value in ("false", "0", "no", "off", "unknown"):
                os.environ["GUNICORN_PRELOAD_APP"] = value
                self.assertFalse(_config().preload_app)

    def test_production_wsgi_and_url_import_are_connection_and_thread_free(self):
        # A fresh interpreter catches AppConfig.ready and middleware constructors.
        # No local test database, real service URL or credential is inherited.
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                """
import runpy
import sys
import threading
attempts = []
def no_network(event, args):
    if event == "socket.connect":
        attempts.append(event)
        raise RuntimeError("network during preload")
sys.addaudithook(no_network)
import website.wsgi
from django.urls import get_resolver
_ = get_resolver().url_patterns
runpy.run_path("gunicorn.conf.py")["_check_preload_resources"]()
assert threading.active_count() == 1
assert not attempts
""",
            ],
            cwd=ROOT,
            env={
                **SEALED_RUNTIME_IDENTITY,
                "DTC_ENVIRONMENT": "production",
                "DJANGO_SETTINGS_MODULE": "website.settings.production",
                "DJANGO_SECRET_KEY": secrets.token_urlsafe(64),
                "DJANGO_ALLOWED_HOSTS": "example.invalid",
                "DJANGO_CSRF_TRUSTED_ORIGINS": "https://example.invalid",
                "DATABASE_URL": "postgresql://check:check@127.0.0.1:1/check",
                "READ_DATABASE_URL": "postgresql://check:check@127.0.0.1:1/check",
                "CACHE_REDIS_URL": "redis://127.0.0.1:1/0",
            },
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_pre_fork_refuses_open_db_and_initialized_cache_even_on_recycle(self):
        config = _config()
        db = SimpleNamespace(connection=None)
        with (
            patch("django.db.connections.all", return_value=[db]) as databases,
            patch("django.core.cache.caches.all", return_value=[]) as caches,
        ):
            config.pre_fork(self.server, None)
            databases.assert_called_once_with(initialized_only=True)
            caches.assert_called_once_with(initialized_only=True)
            db.connection = object()
            with self.assertRaisesRegex(RuntimeError, "database"):
                config.pre_fork(self.server, None)
            db.connection = None
            caches.return_value = [object()]
            with self.assertRaisesRegex(RuntimeError, "cache"):
                config.pre_fork(self.server, None)
            self.server.cfg.preload_app = False
            config.pre_fork(self.server, None)

    def test_preload_rejects_application_threads_before_master_services(self):
        config = _config()
        with (
            patch.object(config, "_check_preload_resources"),
            patch("threading.active_count", return_value=2),
            patch("core.health_server.start_for_gunicorn") as start,
            patch("gc.freeze") as freeze,
            self.assertRaisesRegex(RuntimeError, "background thread"),
        ):
            config.when_ready(self.server)
        freeze.assert_not_called()
        start.assert_not_called()

    def test_child_releases_only_its_copy_of_the_master_health_listener(self):
        config = _config()
        health = Mock()
        config._health_server = health
        config.post_fork(self.server, None)
        health._httpd.socket.close.assert_called_once_with()
        health.stop.assert_not_called()
        self.assertIsNone(config._health_server)
