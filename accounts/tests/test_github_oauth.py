"""GitHub callback: profile and addresses fetched concurrently (intake 9faef1b6).

The two GitHub API calls after the token exchange are independent, so the
callback issues them at once.  These tests pin that the shadowing route is
the one Django resolves, that both calls really overlap, that allauth's
result and error handling are unchanged, and that the phase log counts the
pair once, as the wall time the request waited.
"""

from __future__ import annotations

import threading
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


class ConcurrentGitHubCallbackTests(ImportedAccountSignInTestCase):
    def test_callback_route_resolves_to_the_concurrent_adapter(self) -> None:
        path = reverse("github_callback")
        self.assertEqual(path, "/accounts/github/login/callback/")
        self.assertIs(resolve(path).func, github_oauth.oauth2_callback)

    def test_new_github_member_signs_in_with_both_calls_overlapping(self) -> None:
        routes = self.github_routes(
            uid="9faef1b6-concurrent",
            profile_email=None,
            emails=(("concurrent-9faef1b6@example.com", True, True),),
        )
        barrier = threading.Barrier(2, timeout=5)
        plain_get = _FakeProviderSession.get

        def get_after_barrier(
            self: _FakeProviderSession, url: str, headers: object = None, **kwargs: object
        ) -> _FakeResponse:
            barrier.wait()
            return plain_get(self, url, headers=headers, **kwargs)

        with patch.object(_FakeProviderSession, "get", get_after_barrier):
            client, _ = self.sign_in(provider="github", routes=routes)
        self.assertFalse(barrier.broken)
        user = User.objects.get(email="concurrent-9faef1b6@example.com")
        self.assert_signed_in_as(client, user)
        self.assertTrue(
            SocialAccount.objects.filter(
                provider="github", uid="9faef1b6-concurrent", user=user
            ).exists()
        )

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

    def test_phase_log_counts_the_pair_once(self) -> None:
        routes = self.github_routes(
            uid="46", profile_email=None, emails=(("b@example.com", True, True),)
        )
        phases = SignInPhases(started=0.0)
        token = _current.set(phases)
        try:
            self._complete(_FakeProviderSession(routes))
        finally:
            _current.reset(token)
        self.assertEqual(phases.counts.get("provider"), 1)
