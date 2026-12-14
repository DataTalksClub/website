"""Viewer class and page-cache labels for the real-traffic access log (t4291u)."""

from __future__ import annotations

import logging
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.utils.functional import SimpleLazyObject
from gunicorn.config import Config  # type: ignore[import-untyped]

from core.access_log_context import (
    AUTH_ENVIRON_KEY,
    PAGE_CACHE_ENVIRON_KEY,
    ROUTE_ENVIRON_KEY,
    UNMATCHED_ROUTE,
    is_authenticated,
    route_template,
)
from core.gunicorn_logging import RecipientTokenSafeLogger, redact_token_path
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


def test_internal_access_log_preserves_only_the_route_template_or_prefix() -> None:
    for fields, expected in (
        ({}, "/internal/*"),
        ({ROUTE_ENVIRON_KEY: UNMATCHED_ROUTE}, "/internal/*"),
        ({ROUTE_ENVIRON_KEY: "/internal/<slug:name>"}, "/internal/<slug:name>"),
    ):
        line = _render(fields, path="/internal/synthetic-private-path", status="404 Not Found")
        assert f'"GET {expected} HTTP/1.1"' in line
        assert "synthetic-private-path" not in line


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
        self.assertIn(" authenticated=false ", line)

    def test_logged_in_line(self) -> None:
        user = get_user_model().objects.create_user(
            username="fields@example.invalid", email="fields@example.invalid"
        )
        self.client.force_login(user)
        line = self._line_for(self.client.get("/sponsors"))
        self.assertIn(" authenticated=true ", line)
        self.assertNotIn("fields@example.invalid", line)

    def test_server_error_line_keeps_status(self) -> None:
        line = self._line_for(self.client.get("/sponsors"), status="500 Internal Server Error")
        self.assertIn("status=500 duration_ms=1234 ", line)

    def test_onboarding_confirm_token_is_redacted_but_outcome_is_logged(self) -> None:
        line = _render(
            {"dtc.onboarding": "confirmed"},
            status="302 Found",
            path="/onboarding/confirm/synthetic-token/",
        )
        self.assertIn("onboarding=confirmed", line)
        self.assertNotIn("synthetic-token", line)

    def test_certificate_paths_hide_the_full_django_signing_token(self) -> None:
        for token in ("signed-data:timestamp:signature", "signed-data%3Atimestamp%3Asignature"):
            for suffix in ("", "preview.png"):
                with self.subTest(token=token, suffix=suffix):
                    path = f"/surveys/community-survey-2026/certificate/{token}/{suffix}"
                    route = f"/surveys/<slug:slug>/certificate/<str:token>/{suffix}"
                    request = RequestFactory().get(path)
                    self.assertEqual(route_template(request), route)
                    line = _render({ROUTE_ENVIRON_KEY: route}, path=request.path_info)
                    self.assertIn(f'"GET {route} HTTP/1.1"', line)
                    self.assertNotIn("signature", line)
                    self.assertIn('"GET - HTTP/1.1"', _render({}, path=path))
                    self.assertEqual(
                        redact_token_path(path),
                        f"/surveys/community-survey-2026/certificate/[token]/{suffix}",
                    )

    def test_session_cookie_without_user_is_authenticated(self) -> None:
        self.client.cookies["sessionid"] = "stale-session-canary"
        response = self.client.get("/sponsors")
        self.assertEqual(response.wsgi_request.META[AUTH_ENVIRON_KEY], "session")
        line = self._line_for(response)
        self.assertIn(" authenticated=true ", line)
        self.assertNotIn("stale-session-canary", line)

    def test_csrf_cookie_alone_is_not_authenticated(self) -> None:
        self.client.cookies["csrftoken"] = "csrf-canary"
        line = self._line_for(self.client.get("/sponsors"))
        self.assertIn(" authenticated=false ", line)

    def test_cookie_free_request_checks_a_resolved_user_without_resolving_a_lazy_user(self) -> None:
        request = RequestFactory().get("/sponsors")
        load_user = Mock(return_value=SimpleNamespace(is_authenticated=True))
        request.__dict__["user"] = SimpleLazyObject(load_user)
        self.assertFalse(is_authenticated(request, "anon"))
        load_user.assert_not_called()

        request.user = get_user_model()()
        self.assertTrue(is_authenticated(request, "anon"))

    def test_concrete_path_never_reaches_the_line(self) -> None:
        line = _render(
            {"dtc.route": "/people/<slug:slug>/"},
            path="/people/jane.doe@example.invalid/",
        )
        self.assertIn('"GET /people/<slug:slug>/ HTTP/1.1" 200 10 1234000 ', line)
        self.assertNotIn("jane.doe", line)
        unmatched = _render({"dtc.route": "unmatched"}, path="/someone@example.invalid")
        self.assertIn('"GET unmatched HTTP/1.1" ', unmatched)
        self.assertNotIn("example.invalid", unmatched)
        before_django = _render({}, path="/apex-redirect/name@example.invalid")
        self.assertIn('"GET - HTTP/1.1" ', before_django)
        self.assertNotIn("example.invalid", before_django)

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
        self.assertIn(" authenticated=true ", with_cookie)
        self.assertNotIn("secret-canary", with_cookie)


class CrawlerLabelTests(TestCase):
    """Crawler family, edge partition and query presence (intake a76a3764)."""

    GOOGLEBOT = (
        "Mozilla/5.0 (Linux; Android 6.0.1; Nexus 5X Build/MMB29P) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36 "
        "(compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
    )

    def test_family_partition_and_query_flag_reach_the_line_without_raw_values(self) -> None:
        response = self.client.get(
            "/sponsors?secret-query-canary=1",
            HTTP_USER_AGENT=self.GOOGLEBOT,
            HTTP_X_DTC_CACHE_PARTITION="private-request-id-canary",
        )
        meta = response.wsgi_request.META
        self.assertEqual(meta["dtc.ua"], "googlebot")
        self.assertEqual(meta["dtc.edge"], "private")
        self.assertEqual(meta["dtc.qs"], "1")
        line = _render({k: v for k, v in meta.items() if k.startswith("dtc.")}, path="/sponsors")
        self.assertIn(" ua=googlebot edge=private qs=1 ", line)
        for raw in ("Googlebot/2.1", "Nexus", "request-id-canary", "secret-query-canary"):
            self.assertNotIn(raw, line)

    def test_labels_for_other_clients(self) -> None:
        for agent, partition, expected in (
            (
                "Mozilla/5.0 (compatible; DotBot/1.2; +https://opensiteexplorer.org/dotbot)",
                "public-v1",
                ("dotbot", "public"),
            ),
            (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36",
                "",
                ("chrome", "none"),
            ),
            ("", "", ("unknown", "none")),
        ):
            with self.subTest(agent=agent):
                headers = {"user-agent": agent}
                if partition:
                    headers["x-dtc-cache-partition"] = partition
                meta = self.client.get("/sponsors", headers=headers).wsgi_request.META
                self.assertEqual((meta["dtc.ua"], meta["dtc.edge"]), expected)
                self.assertEqual(meta["dtc.qs"], "0")

    def test_requests_answered_before_django_log_dashes(self) -> None:
        line = _render({}, path="/static/app.css")
        self.assertIn(" ua=- edge=- qs=- ", line)


class QueryNamesLabelTests(TestCase):
    """qk= names the query parameters, never their values (intake 9da950e8)."""

    def test_names_are_sorted_and_values_never_logged(self) -> None:
        from core.access_log_context import QUERY_NAMES_ENVIRON_KEY

        response = self.client.get(
            "/sponsors?utm_source=newsletter-canary&cohort=2025&fbclid=secret-canary"
        )
        label = response.wsgi_request.META[QUERY_NAMES_ENVIRON_KEY]
        self.assertEqual(label, "cohort,fbclid,utm_source")
        line = _render({QUERY_NAMES_ENVIRON_KEY: label}, path="/sponsors")
        self.assertIn(" qk=cohort,fbclid,utm_source", line)
        self.assertNotIn("canary", line)

    def test_no_query_logs_a_dash(self) -> None:
        from core.access_log_context import QUERY_NAMES_ENVIRON_KEY

        response = self.client.get("/sponsors")
        self.assertEqual(response.wsgi_request.META[QUERY_NAMES_ENVIRON_KEY], "-")
        self.assertIn(" qk=-", _render({}, path="/sponsors"))

    def test_names_that_could_carry_data_are_masked_and_long_lists_capped(self) -> None:
        from core.access_log_context import query_names

        self.assertEqual(query_names("a1b2c3d4e5=1&page=2"), "?,page")
        self.assertEqual(query_names("x" * 40 + "=1"), "?")
        self.assertEqual(query_names("bare-token-canary"), "?")
        self.assertEqual(query_names("plain"), "?")
        self.assertEqual(query_names("user%40example.invalid=1"), "?")
        many = "&".join(f"p{letter}=1" for letter in "abcdefghij")
        self.assertEqual(query_names(many), "pa,pb,pc,pd,pe,pf,pg,ph,+")
