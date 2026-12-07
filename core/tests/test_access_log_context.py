"""Viewer class and page-cache labels for the real-traffic access log (t4291u)."""

from __future__ import annotations

import logging
from io import StringIO
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from gunicorn.config import Config  # type: ignore[import-untyped]

from core.access_log_context import (
    AUTH_ENVIRON_KEY,
    PAGE_CACHE_ENVIRON_KEY,
    ROUTE_ENVIRON_KEY,
    UNMATCHED_ROUTE,
    route_template,
)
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
        self.assertIn(" auth=user pcache=hit ", lines[0])
        self.assertIn(" auth=- pcache=- ", lines[1])
        self.assertNotIn("secret-canary", stream.getvalue())


def _render(environ_extra: dict[str, str], *, status: str = "200 OK", path: str = "/") -> str:
    config = Config()
    config.set("accesslog", "-")
    config.set("access_log_format", GUNICORN_ACCESS_LOG_FORMAT)
    gunicorn_logger = RecipientTokenSafeLogger(config)
    stream = StringIO()
    access_logger = logging.Logger("t4291u.fields")
    access_logger.addHandler(logging.StreamHandler(stream))
    access_logger.propagate = False
    gunicorn_logger.access_log = access_logger
    environ = {
        "REQUEST_METHOD": "GET",
        "RAW_URI": path,
        "PATH_INFO": path,
        "SERVER_PROTOCOL": "HTTP/1.1",
        **environ_extra,
    }
    gunicorn_logger.access(
        SimpleNamespace(status=status, sent=10, headers=[]),
        SimpleNamespace(headers=[]),
        environ,
        SimpleNamespace(seconds=1, microseconds=234000),
    )
    return stream.getvalue().strip()


class ResponseTimeFieldsTests(TestCase):
    """duration_ms, status, route template and authenticated on every line (t4291u)."""

    def _line_for(self, response, **kwargs) -> str:  # type: ignore[no-untyped-def]
        meta = response.wsgi_request.META
        extra = {k: v for k, v in meta.items() if k.startswith("dtc.")}
        return _render(extra, path=response.wsgi_request.path_info, **kwargs)

    def test_anonymous_line(self) -> None:
        line = self._line_for(self.client.get("/sponsors"))
        self.assertIn("status=200 duration_ms=1234 ", line)
        self.assertIn('route="/sponsors', line)
        self.assertTrue(line.endswith(" authenticated=false"), line)

    def test_logged_in_line(self) -> None:
        user = get_user_model().objects.create_user(
            username="fields@example.invalid", email="fields@example.invalid"
        )
        self.client.force_login(user)
        line = self._line_for(self.client.get("/sponsors"))
        self.assertTrue(line.endswith(" authenticated=true"), line)
        self.assertNotIn("fields@example.invalid", line)

    def test_server_error_line_keeps_status(self) -> None:
        line = self._line_for(self.client.get("/sponsors"), status="500 Internal Server Error")
        self.assertIn("status=500 duration_ms=1234 ", line)

    def test_homepage_route_is_labelled_root_not_unmatched(self) -> None:
        response = self.client.get("/")
        self.assertEqual(response.wsgi_request.META[ROUTE_ENVIRON_KEY], "/")
        line = self._line_for(response)
        self.assertIn('route="/"', line)
        # Also verify the page-cache-hit path where resolver_match is absent.
        cached_request = RequestFactory().get("/")
        self.assertEqual(route_template(cached_request), "/")

    def test_route_is_a_template_not_the_concrete_path(self) -> None:
        response = self.client.get("/definitely-not-a-route-12345")
        self.assertEqual(response.wsgi_request.META[ROUTE_ENVIRON_KEY], UNMATCHED_ROUTE)
        line = self._line_for(response, status="404 Not Found")
        self.assertIn('route="unmatched"', line)
        self.assertNotIn('12345"', line.split("route=")[1])
        unresolved_request = RequestFactory().get("/definitely-not-a-route-12345")
        self.assertEqual(route_template(unresolved_request), UNMATCHED_ROUTE)

    def test_static_line_is_labelled_without_django(self) -> None:
        anon = _render({}, path="/static/app.css")
        self.assertIn('route="/static/*" authenticated=false', anon)
        with_cookie = _render({"HTTP_COOKIE": "sessionid=secret-canary"}, path="/static/app.css")
        self.assertTrue(with_cookie.endswith("authenticated=true"), with_cookie)
        self.assertNotIn("secret-canary", with_cookie)
