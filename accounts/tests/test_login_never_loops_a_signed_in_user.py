"""The login view never bounces a signed-in user into a redirect loop.

allauth forwards a signed-in user who opens the login page to ``next``.  If
that page denies the account by redirecting to sign in, the two would bounce
until the browser stops with "too many redirects".  The second forward to the
same place within a few seconds renders the sign-in page with a no-access
notice (403) instead.
"""

from __future__ import annotations

from unittest import mock

from allauth.socialaccount.models import SocialAccount
from django.contrib.auth import get_user_model
from django.contrib.auth.views import redirect_to_login
from django.http import HttpResponse
from django.test import Client, TestCase, override_settings
from django.urls import include, path

from accounts.views import login as login_view

MAX_HOPS = 6
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
LOOPING_PATH = "/always-sends-you-to-sign-in/?status=pending"
LOGIN_FOR_LOOPING_PATH = "/accounts/login/?next=/always-sends-you-to-sign-in/%3Fstatus%3Dpending"


def always_sends_you_to_sign_in(request):
    """A misbehaving gate: it sends every visitor, even a signed-in one, to sign in."""

    return redirect_to_login(request.get_full_path(), "/accounts/login/")


def plain_page(request):
    return HttpResponse("ok")


urlpatterns = [
    path("always-sends-you-to-sign-in/", always_sends_you_to_sign_in),
    path("plain-page/", plain_page),
    path("", include("website.urls")),
]


def follow(client: Client, url: str) -> list[tuple[int, str]]:
    chain: list[tuple[int, str]] = []
    for _ in range(MAX_HOPS):
        response = client.get(url)
        chain.append((response.status_code, url))
        if response.status_code not in REDIRECT_STATUSES:
            return chain
        url = response.headers["Location"]
    return chain


@override_settings(ROOT_URLCONF=__name__)
class LoginViewLoopBreakerTests(TestCase):
    def _signed_in(self, username: str, *, social_only: bool = False, **flags) -> Client:
        user = get_user_model().objects.create_user(
            username=username,
            email=f"{username}@example.invalid",
            password=None if social_only else "a-long-test-password",
            **flags,
        )
        if social_only:
            SocialAccount.objects.create(user=user, provider="google", uid=f"uid-{username}")
        client = Client()
        client.force_login(user)
        return client

    def test_a_page_that_always_sends_signed_in_users_to_sign_in_stops_after_one_round(
        self,
    ) -> None:
        for name, client in (
            ("superuser", self._signed_in("su", is_staff=True, is_superuser=True)),
            ("staff", self._signed_in("staff", is_staff=True)),
            ("learner", self._signed_in("learner")),
            (
                "social-only superuser",
                self._signed_in("social", social_only=True, is_superuser=True),
            ),
        ):
            with self.subTest(name):
                chain = follow(client, LOOPING_PATH)
                self.assertLess(len(chain), MAX_HOPS, f"redirect loop: {chain}")
                self.assertEqual(
                    chain,
                    [
                        (302, LOOPING_PATH),
                        (302, LOGIN_FOR_LOOPING_PATH),
                        (302, LOOPING_PATH),
                        (403, LOGIN_FOR_LOOPING_PATH),
                    ],
                )
                response = client.get(LOOPING_PATH, follow=False)
                self.assertEqual(response.status_code, 302)

    def test_the_stop_renders_the_sign_in_page_with_a_no_access_notice(self) -> None:
        client = self._signed_in("notice", is_staff=True, is_superuser=True)
        follow(client, LOOPING_PATH)
        client.get(LOOPING_PATH)
        client.get(LOGIN_FOR_LOOPING_PATH)
        client.get(LOOPING_PATH)
        response = client.get(LOGIN_FOR_LOOPING_PATH)
        self.assertEqual(response.status_code, 403)
        self.assertContains(response, login_view.NO_ACCESS_MESSAGE, status_code=403)
        self.assertContains(response, 'id="no-access-notice"', status_code=403)
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_a_signed_in_user_is_still_forwarded_to_a_page_that_serves_them(self) -> None:
        client = self._signed_in("forwarded")
        response = client.get("/accounts/login/?next=/plain-page/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/plain-page/")
        self.assertEqual(client.get(response.headers["Location"]).status_code, 200)

    def test_a_later_sign_in_link_to_the_same_page_forwards_again(self) -> None:
        client = self._signed_in("later")
        clock = 1_000_000.0
        with mock.patch.object(login_view.time, "time", side_effect=lambda: clock):
            first = client.get("/accounts/login/?next=/plain-page/")
            clock += login_view.AUTHENTICATED_FORWARD_LOOP_SECONDS + 1
            second = client.get("/accounts/login/?next=/plain-page/")
        self.assertEqual((first.status_code, second.status_code), (302, 302))

    def test_anonymous_visitors_see_the_sign_in_page(self) -> None:
        chain = follow(Client(), LOOPING_PATH)
        self.assertEqual(chain, [(302, LOOPING_PATH), (200, LOGIN_FOR_LOOPING_PATH)])
