"""Viewer class and page-cache labels for the real-traffic access log (t4291u)."""

from __future__ import annotations

import logging
from io import StringIO
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from gunicorn.config import Config  # type: ignore[import-untyped]

from core.access_log_context import AUTH_ENVIRON_KEY, PAGE_CACHE_ENVIRON_KEY
from core.gunicorn_logging import RecipientTokenSafeLogger
from core.page_cache import reset_page_cache_state
from core.source_policy import GUNICORN_ACCESS_LOG_FORMAT


class AccessLogContextTests(TestCase):
    def test_anonymous_request_is_labelled_anon(self) -> None:
        response = self.client.get("/sponsors")
        self.assertEqual(response.wsgi_request.META[AUTH_ENVIRON_KEY], "anon")

    def test_logged_in_request_is_labelled_user(self) -> None:
        user = get_user_model().objects.create_user(
            username="access-log@example.invalid", email="access-log@example.invalid"
        )
        self.client.force_login(user)
        response = self.client.get("/sponsors")
        self.assertEqual(response.wsgi_request.META[AUTH_ENVIRON_KEY], "user")

    def test_stale_session_cookie_is_labelled_session(self) -> None:
        self.client.cookies["sessionid"] = "not-a-real-session"
        response = self.client.get("/sponsors")
        self.assertEqual(response.wsgi_request.META[AUTH_ENVIRON_KEY], "session")

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_page_cache_outcome_is_labelled(self) -> None:
        reset_page_cache_state()
        self.addCleanup(reset_page_cache_state)
        first = self.client.get("/sponsors")
        second = self.client.get("/sponsors")
        self.assertEqual(first.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "miss")
        self.assertEqual(second.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "hit")
        self.assertEqual(second.wsgi_request.META[AUTH_ENVIRON_KEY], "anon")

    def test_access_format_renders_labels_and_dashes_when_absent(self) -> None:
        config = Config()
        config.set("accesslog", "-")
        config.set("access_log_format", GUNICORN_ACCESS_LOG_FORMAT)
        gunicorn_logger = RecipientTokenSafeLogger(config)
        stream = StringIO()
        access_logger = logging.Logger("t4291u.access")
        access_logger.addHandler(logging.StreamHandler(stream))
        access_logger.propagate = False
        gunicorn_logger.access_log = access_logger
        response = SimpleNamespace(status="200 OK", sent=10, headers=[])
        request = SimpleNamespace(headers=[("Cookie", "sessionid=secret-canary")])
        base = {
            "REQUEST_METHOD": "GET",
            "RAW_URI": "/",
            "PATH_INFO": "/",
            "SERVER_PROTOCOL": "HTTP/1.1",
            "HTTP_COOKIE": "sessionid=secret-canary",
        }
        delta = SimpleNamespace(seconds=0, microseconds=1500)
        gunicorn_logger.access(
            response,
            request,
            {**base, AUTH_ENVIRON_KEY: "user", PAGE_CACHE_ENVIRON_KEY: "hit"},
            delta,
        )
        gunicorn_logger.access(response, request, dict(base), delta)
        lines = stream.getvalue().splitlines()
        self.assertTrue(lines[0].endswith(" auth=user pcache=hit"), lines[0])
        self.assertTrue(lines[1].endswith(" auth=- pcache=-"), lines[1])
        self.assertNotIn("secret-canary", stream.getvalue())
