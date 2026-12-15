"""Expired-Studio-session recovery: denial stays closed, GET offers sign-in again.

The recovery page (accounts.staff_session_renewal via studio.auth) is offered
only to an authenticated staff account whose grants and identity state are
intact but whose bound StaffSession no longer resolves, and only on GET/HEAD.
It never authorizes anything, never mints a StaffSession, and the only way
back is a real sign-out plus a normal sign-in.  The sign-in leg uses the
supported development-owner fixture (staff password sign-in stays disallowed
for ordinary accounts; no auth policy changes here).
"""

from __future__ import annotations

import re

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.development_owner import bootstrap_development_owner
from accounts.navigation import login_url_for_path
from accounts.studio_sessions import SESSION_REFERENCE_KEY
from accounts.studio_test_support import make_studio_user
from core.bootstrap import RuntimeEnvironment
from core.models import AuditEvent, StaffSession

OWNER_EMAIL = "synthetic-owner@example.test"
OWNER_PASSWORD = "safe-development-password-107"
_NEXT_INPUT = re.compile(rb'name="next"\s+value="([^"]+)"')
_CSRF_INPUT = re.compile(rb'name="csrfmiddlewaretoken"\s+value="([^"]+)"')


def _expire_studio_session(client: Client) -> str:
    """Revoke the client's StaffSession row, modeling idle/absolute expiry."""

    session_id = client.session[SESSION_REFERENCE_KEY]
    record = StaffSession.objects.get(id=session_id)
    StaffSession.objects.filter(id=session_id).update(
        revoked_at=max(timezone.now(), record.authenticated_at)
    )
    return session_id


class StudioSessionRenewalTests(TestCase):
    def test_expired_session_home_get_offers_sign_in_again(self) -> None:
        user = make_studio_user(username="renew-home", roles=("site_admin",))
        client = Client(enforce_csrf_checks=True)
        client.force_login(user)
        session_id = _expire_studio_session(client)
        response = client.get(reverse("studio:home"))
        self.assertEqual(response.status_code, 403)
        self.assertContains(response, "Your Studio session ended", status_code=403)
        self.assertContains(response, 'action="/auth/logout/"', status_code=403)
        expected_next = login_url_for_path("/studio/").encode()
        match = _NEXT_INPUT.search(response.content)
        assert match is not None
        self.assertEqual(match.group(1), expected_next)
        # The denial stays a denial: private, unindexed, and nothing was
        # authorized or minted behind the visitor's back.
        self.assertIn("private", response.headers["Cache-Control"])
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.headers["X-Robots-Tag"], "noindex, nofollow")
        # The handoff writes no denial audit of its own and grants nothing.
        self.assertFalse(AuditEvent.objects.exists())
        self.assertFalse(StaffSession.objects.filter(revoked_at__isnull=True).exists())
        self.assertTrue(
            StaffSession.objects.filter(id=session_id, revoked_at__isnull=False).exists()
        )

    @override_settings(
        RUNTIME_ENVIRONMENT=RuntimeEnvironment.TEST,
        DEVELOPMENT_OWNER_LOGIN_ENABLED=True,
    )
    def test_sign_out_then_real_sign_in_returns_to_the_same_page(self) -> None:
        cache.clear()
        bootstrap_development_owner(
            email=OWNER_EMAIL,
            password=OWNER_PASSWORD,
            reset_password=False,
            allow_test=True,
        )
        owner = get_user_model().objects.get(email=OWNER_EMAIL)
        EmailAddress.objects.create(user=owner, email=OWNER_EMAIL, primary=True, verified=True)
        client = Client(enforce_csrf_checks=True)
        client.force_login(owner)
        old_session_id = _expire_studio_session(client)
        page = client.get(reverse("studio:home"))
        self.assertEqual(page.status_code, 403)
        csrf = _CSRF_INPUT.search(page.content)
        assert csrf is not None
        next_url = _NEXT_INPUT.search(page.content)
        assert next_url is not None
        # The offered action signs the person out through the normal logout
        # view, clearing the dead StaffSession reference with the session.
        response = client.post(
            reverse("logout"),
            {
                "next": next_url.group(1).decode(),
                "csrfmiddlewaretoken": csrf.group(1).decode(),
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/accounts/login/?next=%2Fstudio%2F")
        self.assertNotIn("_auth_user_id", client.session)
        self.assertNotIn(SESSION_REFERENCE_KEY, client.session)
        # The normal sign-in flow: the login page the logout landed on, then a
        # real supported sign-in carrying the same ``next``.
        login_page = client.get("/accounts/login/?next=%2Fstudio%2F")
        self.assertEqual(login_page.status_code, 200)
        signed_in = client.post(
            "/accounts/login/?next=%2Fstudio%2F",
            {
                "login": OWNER_EMAIL,
                "password": OWNER_PASSWORD,
                "csrfmiddlewaretoken": client.cookies["csrftoken"].value,
            },
        )
        self.assertEqual(signed_in.status_code, 302)
        self.assertEqual(signed_in["Location"], "/studio/")
        fresh = StaffSession.objects.filter(revoked_at__isnull=True)
        self.assertEqual(fresh.count(), 1)
        self.assertNotEqual(str(fresh.get().id), old_session_id)
        self.assertEqual(client.get(reverse("studio:home")).status_code, 200)

    def test_account_without_the_grant_keeps_the_plain_denial(self) -> None:
        user = make_studio_user(username="renew-no-grant", roles=())
        client = Client(enforce_csrf_checks=True)
        client.force_login(user)
        _expire_studio_session(client)
        response = client.get(reverse("studio:home"))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.content, b"Studio access denied")
        self.assertNotContains(response, "Sign in again", status_code=403)

    def test_unsafe_method_keeps_the_plain_denial(self) -> None:
        user = make_studio_user(username="renew-post", roles=("site_admin",))
        client = Client(enforce_csrf_checks=True)
        client.force_login(user)
        _expire_studio_session(client)
        page = client.get(reverse("studio:home"))
        csrf = _CSRF_INPUT.search(page.content)
        assert csrf is not None
        response = client.post(
            reverse("studio:home"),
            HTTP_X_CSRFTOKEN=csrf.group(1).decode(),
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.content, b"Studio access denied")
        self.assertNotContains(response, "Sign in again", status_code=403)

    def test_anonymous_visitor_is_still_sent_to_sign_in_normally(self) -> None:
        response = Client().get(reverse("studio:home"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], login_url_for_path("/studio/"))
