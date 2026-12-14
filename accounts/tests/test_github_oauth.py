"""GitHub callback: concurrent ``/user`` + ``/user/emails`` fetch with early return.

Both endpoints fire at once on the warm 2-connection ``api.github.com``
pool, so a new sign-up waits on ``max(/user, /user/emails)`` instead of
their sum.  The profile result is awaited first: a returning
``(provider, uid)`` -- or a profile carrying an explicit verified-email
boolean -- returns without waiting for ``/user/emails`` (its payload is
discarded), so verified-email ownership rules are unchanged: a bare public
``/user`` ``email`` never counts, only an explicit boolean or GitHub's own
verified ``emails`` list does.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any
from unittest.mock import patch

import requests
from allauth.socialaccount.models import SocialAccount
from django.test import RequestFactory
from django.urls import resolve, reverse

from accounts import github_oauth
from accounts.auth import ConsolidatingSocialAccountAdapter
from accounts.models import User
from accounts.signin_phases import SignInPhases, _current
from accounts.tests.test_imported_account_social_matching import (
    GITHUB_EMAILS_URL,
    GITHUB_PROFILE_URL,
    ImportedAccountSignInTestCase,
    _FakeProviderSession,
    _FakeResponse,
)


class _StatusSession(_FakeProviderSession):
    def __init__(self, routes: dict[str, object], statuses: dict[str, int]) -> None:
        super().__init__(routes)
        self._statuses = statuses

    def get(self, url: str, headers: object = None, **kwargs: object) -> _FakeResponse:
        if url in self._statuses:
            return _FakeResponse({}, status_code=self._statuses[url])
        return super().get(url, headers=headers, **kwargs)


class _Token:
    token = "synthetic-access-token-not-a-secret"  # nosec B105


class _InlineExecutor:
    """Run submitted work on the calling thread, for deterministic URL assertions."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs

    def submit(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Future:
        future: Future[Any] = Future()
        try:
            future.set_result(func(*args, **kwargs))
        except BaseException as error:  # Workers capture their own errors; belt and braces.
            future.set_exception(error)
        return future

    def shutdown(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs


def _inline_concurrency() -> Any:
    """Patch the callback's pool to run inline so both fetches are observed in order."""

    return patch.object(github_oauth, "ThreadPoolExecutor", _InlineExecutor)


class ConcurrentGitHubCallbackTests(ImportedAccountSignInTestCase):
    def test_callback_route_resolves_to_the_concurrent_adapter(self) -> None:
        path = reverse("github_callback")
        self.assertEqual(path, "/accounts/github/login/callback/")
        self.assertIs(resolve(path).func, github_oauth.oauth2_callback)
        self.assertEqual(
            github_oauth.ConcurrentGitHubOAuth2Adapter.headers,
            {"Accept": "application/json"},
        )

    def test_profile_with_explicit_verified_email_flag_ignores_fetched_emails(self) -> None:
        routes = self.github_routes(
            uid="gh-verified-flag-skip",
            profile_email="verified-flag@example.com",
            emails=(("unrelated-fetched@example.com", True, True),),
        )
        profile_payload = routes[GITHUB_PROFILE_URL]
        assert isinstance(profile_payload, dict)
        profile_payload["email_verified"] = True

        urls_called: list[str] = []
        plain_get = _FakeProviderSession.get

        def recording_get(
            self: _FakeProviderSession, url: str, headers: object = None, **kwargs: object
        ) -> _FakeResponse:
            urls_called.append(url)
            return plain_get(self, url, headers=headers, **kwargs)

        with (
            patch.object(_FakeProviderSession, "get", recording_get),
            _inline_concurrency(),
        ):
            client, response = self.sign_in(provider="github", routes=routes, follow=False)

        self.assertEqual(response.status_code, 302)
        # Both endpoints fire at once; the synthesized profile address wins.
        self.assertEqual(urls_called, [GITHUB_PROFILE_URL, GITHUB_EMAILS_URL])
        user = User.objects.get(email="verified-flag@example.com")
        self.assert_signed_in_as(client, user)

    def test_profile_with_unverified_public_email_still_fetches_emails_endpoint(self) -> None:
        routes = self.github_routes(
            uid="gh-unverified-public-email",
            profile_email="public-only@example.com",
            emails=(("verified-primary@example.com", True, True),),
        )
        urls_called: list[str] = []
        plain_get = _FakeProviderSession.get

        def recording_get(
            self: _FakeProviderSession, url: str, headers: object = None, **kwargs: object
        ) -> _FakeResponse:
            urls_called.append(url)
            return plain_get(self, url, headers=headers, **kwargs)

        with patch.object(_FakeProviderSession, "get", recording_get):
            client, response = self.sign_in(provider="github", routes=routes, follow=False)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(urls_called, [GITHUB_PROFILE_URL, GITHUB_EMAILS_URL])
        user = User.objects.get(pk=int(client.session["_auth_user_id"]))
        self.assert_signed_in_as(client, user)
        from allauth.account.models import EmailAddress

        self.assertTrue(
            EmailAddress.objects.filter(
                user=user,
                email="verified-primary@example.com",
                verified=True,
                primary=True,
            ).exists()
        )

    def test_new_github_member_signs_in_and_returning_login_discards_emails(self) -> None:
        routes = self.github_routes(
            uid="9faef1b6-returning-skip",
            profile_email=None,
            emails=(("returning-skip@example.com", True, True),),
        )
        urls_called: list[str] = []
        plain_get = _FakeProviderSession.get

        def recording_get(
            self: _FakeProviderSession, url: str, headers: object = None, **kwargs: object
        ) -> _FakeResponse:
            urls_called.append(url)
            return plain_get(self, url, headers=headers, **kwargs)

        with (
            patch.object(_FakeProviderSession, "get", recording_get),
            _inline_concurrency(),
        ):
            client, _ = self.sign_in(provider="github", routes=routes)
            self.assertEqual(urls_called, [GITHUB_PROFILE_URL, GITHUB_EMAILS_URL])

            user = User.objects.get(email="returning-skip@example.com")
            self.assert_signed_in_as(client, user)
            self.assertTrue(
                SocialAccount.objects.filter(
                    provider="github", uid="9faef1b6-returning-skip", user=user
                ).exists()
            )

            urls_called.clear()
            returning_client, _ = self.sign_in(provider="github", routes=routes)
            self.assert_signed_in_as(returning_client, user)
            # Both endpoints still fire at once, but the returning sign-in
            # never inspects the fetched addresses: no ``emails`` key, so the
            # stored row keeps its shape and is not rewritten for them.
            self.assertEqual(urls_called, [GITHUB_PROFILE_URL, GITHUB_EMAILS_URL])
            stored = SocialAccount.objects.get(provider="github", uid="9faef1b6-returning-skip")
            self.assertNotIn("emails", stored.extra_data)

    def _complete(self, session: _FakeProviderSession) -> dict[str, Any]:
        request = RequestFactory().get("/accounts/github/login/callback/")
        adapter = github_oauth.ConcurrentGitHubOAuth2Adapter(request=request)
        captured: dict[str, Any] = {}

        def capture(_provider: object, _request: object, extra_data: dict[str, Any]) -> object:
            captured.update(extra_data)
            return object()

        with (
            patch.object(
                ConsolidatingSocialAccountAdapter,
                "get_requests_session",
                lambda _self: session,
            ),
            patch.object(type(adapter.get_provider()), "sociallogin_from_response", capture),
        ):
            adapter.complete_login(request, None, _Token())
        return captured

    def test_profile_and_addresses_are_combined_as_allauth_does(self) -> None:
        routes = self.github_routes(
            uid="42", profile_email=None, emails=(("a@example.com", True, True),)
        )
        data = self._complete(_FakeProviderSession(routes))
        self.assertEqual(data["id"], "42")
        self.assertEqual(data["emails"], routes[GITHUB_EMAILS_URL])

    def test_missing_addresses_endpoint_keeps_the_profile_only(self) -> None:
        routes = self.github_routes(uid="43", profile_email="p@example.com", emails=())
        data = self._complete(_StatusSession(routes, {GITHUB_EMAILS_URL: 404}))
        self.assertEqual(data["email"], "p@example.com")
        self.assertNotIn("emails", data)

    def test_profile_error_still_fails_the_sign_in(self) -> None:
        routes = self.github_routes(uid="44", profile_email=None, emails=())
        with self.assertRaises(requests.HTTPError):
            self._complete(_StatusSession(routes, {GITHUB_PROFILE_URL: 401}))

    def test_addresses_error_still_fails_the_sign_in(self) -> None:
        routes = self.github_routes(uid="45", profile_email=None, emails=())
        with self.assertRaises(requests.HTTPError):
            self._complete(_StatusSession(routes, {GITHUB_EMAILS_URL: 500}))

    def test_profile_and_emails_start_together(self) -> None:
        """Both fetches overlap on the pool: ``/user`` does not wait for ``/user/emails``."""

        routes = self.github_routes(
            uid="overlap-1", profile_email=None, emails=(("o@example.com", True, True),)
        )
        entered = {
            GITHUB_PROFILE_URL: threading.Event(),
            GITHUB_EMAILS_URL: threading.Event(),
        }
        saw_overlap: list[bool] = []
        plain_get = _FakeProviderSession.get

        def overlapping_get(
            self: _FakeProviderSession, url: str, headers: object = None, **kwargs: object
        ) -> _FakeResponse:
            entered[url].set()
            if url == GITHUB_PROFILE_URL:
                saw_overlap.append(entered[GITHUB_EMAILS_URL].wait(timeout=5.0))
            return plain_get(self, url, headers=headers, **kwargs)

        with patch.object(_FakeProviderSession, "get", overlapping_get):
            data = self._complete(_FakeProviderSession(routes))

        self.assertTrue(entered[GITHUB_PROFILE_URL].is_set())
        self.assertTrue(entered[GITHUB_EMAILS_URL].is_set())
        self.assertTrue(
            saw_overlap and saw_overlap[0], "profile fetch never overlapped emails fetch"
        )
        self.assertEqual(data["emails"], routes[GITHUB_EMAILS_URL])

    def test_returning_login_returns_without_waiting_for_emails(self) -> None:
        """A linked ``(provider, uid)`` returns once ``/user`` answers; ``emails`` is discarded."""

        user = User.objects.create_user(username="early-return", email="early-return@example.com")
        SocialAccount.objects.create(user=user, provider="github", uid="early-return-uid")
        routes = self.github_routes(
            uid="early-return-uid",
            profile_email=None,
            emails=(("early-return@example.com", True, True),),
        )
        started = threading.Event()
        finished = threading.Event()
        release = threading.Event()
        plain_get = _FakeProviderSession.get

        def blocking_get(
            self: _FakeProviderSession, url: str, headers: object = None, **kwargs: object
        ) -> _FakeResponse:
            if url == GITHUB_PROFILE_URL:
                # Have the email request in flight before the profile returns.
                started.wait(timeout=5.0)
            elif url == GITHUB_EMAILS_URL:
                started.set()
                release.wait(timeout=10.0)
                finished.set()
            return plain_get(self, url, headers=headers, **kwargs)

        try:
            with patch.object(_FakeProviderSession, "get", blocking_get):
                captured = self._complete(_FakeProviderSession(routes))

            self.assertTrue(started.is_set(), "emails fetch was never fired")
            self.assertFalse(finished.is_set(), "returning sign-in waited for /user/emails")
            self.assertNotIn("emails", captured)
        finally:
            release.set()
        self.assertTrue(finished.wait(timeout=5.0), "background emails fetch never finished")

    def test_emails_failure_does_not_fail_returning_login(self) -> None:
        user = User.objects.create_user(username="emails-500", email="emails-500@example.com")
        SocialAccount.objects.create(user=user, provider="github", uid="emails-500-uid")
        routes = self.github_routes(
            uid="emails-500-uid",
            profile_email=None,
            emails=(("emails-500@example.com", True, True),),
        )
        phases = SignInPhases(started=0.0)
        token = _current.set(phases)
        plain_get = _FakeProviderSession.get

        def failing_get(
            self: _FakeProviderSession, url: str, headers: object = None, **kwargs: object
        ) -> _FakeResponse:
            if url == GITHUB_EMAILS_URL:
                return _FakeResponse({}, status_code=500)
            return plain_get(self, url, headers=headers, **kwargs)

        try:
            with (
                patch.object(_FakeProviderSession, "get", failing_get),
                _inline_concurrency(),
            ):
                captured = self._complete(_FakeProviderSession(routes))
        finally:
            _current.reset(token)
        self.assertNotIn("emails", captured)
        # Only the waited ``/user`` call is recorded.
        self.assertEqual(phases.counts.get("provider"), 1)

    def test_query_email_off_fetches_profile_only(self) -> None:
        from allauth.socialaccount import app_settings as social_app_settings

        routes = self.github_routes(
            uid="query-off-1",
            profile_email="q@example.com",
            emails=(("q@example.com", True, True),),
        )
        urls_called: list[str] = []
        plain_get = _FakeProviderSession.get

        def recording_get(
            self: _FakeProviderSession, url: str, headers: object = None, **kwargs: object
        ) -> _FakeResponse:
            urls_called.append(url)
            return plain_get(self, url, headers=headers, **kwargs)

        with (
            patch.object(_FakeProviderSession, "get", recording_get),
            patch.object(social_app_settings, "QUERY_EMAIL", False, create=True),
            _inline_concurrency(),
        ):
            data = self._complete(_FakeProviderSession(routes))

        self.assertEqual(urls_called, [GITHUB_PROFILE_URL])
        self.assertEqual(data["email"], "q@example.com")
        self.assertNotIn("emails", data)

    def test_phase_log_records_pooled_provider_calls(self) -> None:
        from accounts.auth import _PooledProviderSession

        routes = self.github_routes(
            uid="46", profile_email=None, emails=(("b@example.com", True, True),)
        )

        def fake_send(
            _sess: _PooledProviderSession,
            prep: requests.PreparedRequest,
            **_kwargs: object,
        ) -> requests.Response:
            import json

            resp = requests.Response()
            resp.status_code = 200
            resp.url = prep.url or ""
            resp._content = json.dumps(routes[resp.url]).encode()
            resp.headers["Content-Type"] = "application/json"
            return resp

        phases = SignInPhases(started=0.0)
        token = _current.set(phases)
        try:
            request = RequestFactory().get("/accounts/github/login/callback/")
            adapter = github_oauth.ConcurrentGitHubOAuth2Adapter(request=request)
            with (
                patch.object(_PooledProviderSession, "send", fake_send),
                patch.object(
                    type(adapter.get_provider()),
                    "sociallogin_from_response",
                    lambda *_a: type("Login", (), {})(),
                ),
            ):
                adapter.complete_login(request, None, _Token())
        finally:
            _current.reset(token)
        self.assertEqual(phases.counts.get("provider"), 2)

    def test_access_log_ext_ms_counts_actual_request_thread_calls(self) -> None:
        import io
        import json
        from urllib.parse import parse_qs, urlsplit

        import urllib3
        from allauth.socialaccount.providers.oauth2.client import OAuth2Client
        from django.test import Client
        from urllib3.connectionpool import HTTPConnectionPool

        from accounts.tests.test_imported_account_social_matching import SYNTHETIC_ACCESS_TOKEN
        from core import request_phases
        from core.tests.test_access_log_context import _render

        routes = self.github_routes(
            uid="47", profile_email=None, emails=(("c@example.com", True, True),)
        )

        def fake_urlopen(
            pool: HTTPConnectionPool,
            method: str,
            url: str,
            *args: object,
            **kwargs: object,
        ) -> urllib3.HTTPResponse:
            del method, args, kwargs
            full_url = f"https://{pool.host}{url}"
            if full_url == GITHUB_EMAILS_URL:
                time.sleep(0.08)
            body = json.dumps(routes[full_url]).encode()
            return urllib3.HTTPResponse(
                body=io.BytesIO(body),
                status=200,
                headers={"Content-Type": "application/json"},
                preload_content=False,
            )

        client = Client()
        start = client.post("/accounts/github/login/")
        self.assertEqual(start.status_code, 302)
        state = parse_qs(urlsplit(start.headers["Location"]).query)["state"][0]

        with (
            patch.object(
                OAuth2Client,
                "get_access_token",
                lambda *_a, **_kw: {"access_token": SYNTHETIC_ACCESS_TOKEN},
            ),
            patch.object(
                HTTPConnectionPool,
                "urlopen",
                request_phases._timed_outermost(fake_urlopen, kind="ext"),
            ),
        ):
            response = client.get(
                "/accounts/github/login/callback/",
                {"code": "synthetic-code", "state": state},
                follow=False,
            )
        self.assertEqual(response.status_code, 302)
        meta = {k: v for k, v in response.wsgi_request.META.items() if k.startswith("dtc.")}
        line = _render(meta, path=response.wsgi_request.path, status="302 Found")
        match = re.search(r" ext_n=2 ext_ms=(\d+) ", line)
        self.assertIsNotNone(match, line)
        assert match is not None
        self.assertGreaterEqual(int(match.group(1)), 75)


class GitHubApiKeepWarmTests(ImportedAccountSignInTestCase):
    def test_a_round_keeps_two_api_github_connections_warm(self) -> None:
        """Both parallel callback calls find a warm connection (intake 3ce11420)."""

        from urllib.parse import urlsplit

        from accounts.auth import PROVIDER_KEEPWARM_URLS, keep_provider_connections_warm

        open_now: dict[str, int] = {}
        most_open: dict[str, int] = {}
        reusable: dict[str, int] = {}

        class _Response:
            def __init__(self, host: str) -> None:
                self.host = host

            @property
            def content(self) -> bytes:
                reusable[self.host] = reusable.get(self.host, 0) + 1
                return b""

            def close(self) -> None:
                open_now[self.host] -= 1

        class _Recording(requests.Session):
            def head(self, url: str | bytes, **kwargs: Any) -> Any:  # type: ignore[override]
                host = str(urlsplit(str(url)).hostname)
                open_now[host] = open_now.get(host, 0) + 1
                most_open[host] = max(most_open.get(host, 0), open_now[host])
                return _Response(host)

        self.assertEqual(keep_provider_connections_warm(_Recording()), len(PROVIDER_KEEPWARM_URLS))
        self.assertEqual(most_open["api.github.com"], 2)
        self.assertEqual(most_open["github.com"], 1)
        self.assertEqual(most_open["oauth2.googleapis.com"], 1)
        self.assertEqual(reusable, most_open)
        # Every connection goes back to the shared pool.
        self.assertEqual(set(open_now.values()), {0})

    def test_keepwarm_loop_warms_immediately_before_sleeping(self) -> None:
        """Newly booted worker warms provider TLS sockets before its first interval wait."""

        from accounts import auth as accounts_auth

        events: list[str] = []

        def _record_warm(_session: object) -> int:
            events.append("warm")
            return 4

        def _stop_on_first_wait(_timeout: float) -> bool:
            events.append("wait")
            return True

        with (
            patch.object(
                accounts_auth,
                "_keepwarm_session",
                return_value=object(),
            ),
            patch.object(
                accounts_auth,
                "keep_provider_connections_warm",
                side_effect=_record_warm,
            ),
            patch.object(
                accounts_auth._keepwarm_stop,
                "wait",
                side_effect=_stop_on_first_wait,
            ),
        ):
            accounts_auth._keepwarm_loop()

        self.assertEqual(events, ["warm", "wait"])
