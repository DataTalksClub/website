"""Expired-Studio-session recovery on the public Q&A host pages.

A staff presenter whose Studio StaffSession ended used to see the host-page
denial as raw JSON.  A safe GET now offers the sign-in-again handoff: still a
403 denial, still no authorization, no StaffSession minted, and valid co-host
grants, non-staff visitors, and unsafe methods keep the existing behavior.
The sign-in leg of the recovery flow uses the supported development-owner
fixture (staff password sign-in stays disallowed for ordinary accounts; no
auth policy changes here).
"""

from __future__ import annotations

import re
import uuid
from datetime import timedelta
from typing import Any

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
from event_qna import security, services
from event_qna.models import EventQnaSession
from events.identity import create_event_identity
from test_support.event_pictures import TEST_EVENT_DESCRIPTION, TEST_EVENT_PICTURE

OWNER_EMAIL = "synthetic-owner@example.test"
OWNER_PASSWORD = "safe-development-password-107"
_NEXT_INPUT = re.compile(rb'name="next"\s+value="([^"]+)"')
_CSRF_INPUT = re.compile(rb'name="csrfmiddlewaretoken"\s+value="([^"]+)"')


def _qna_urls(event: Any) -> dict[str, str]:
    base = services.event_qna_path(event)
    return {
        "host": f"{base}/host/",
        "present": f"{base}/present/",
    }


def _make_event() -> Any:
    event = create_event_identity(
        picture=TEST_EVENT_PICTURE,
        description=TEST_EVENT_DESCRIPTION,
        event_type="webinar",
        speakers=[("synthetic-speaker", "Synthetic Speaker")],
        title="Staff session recovery test event",
        source_repository="DataTalksClub/events",
        source_revision=uuid.uuid4().hex,
        source_key=f"staff-recovery-{uuid.uuid4().hex[:8]}",
    )
    services.transition_session(event.content_id, EventQnaSession.State.OPEN)
    return event


def _expire_studio_session(client: Client) -> str:
    """Revoke the client's StaffSession row, modeling idle/absolute expiry."""

    session_id = client.session[SESSION_REFERENCE_KEY]
    record = StaffSession.objects.get(id=session_id)
    StaffSession.objects.filter(id=session_id).update(
        revoked_at=max(timezone.now(), record.authenticated_at)
    )
    return session_id


class QnaStaffSessionRenewalTests(TestCase):
    def test_expired_session_host_and_present_offer_sign_in_again(self) -> None:
        event = _make_event()
        urls = _qna_urls(event)
        user = make_studio_user(username="qna-renew", roles=("site_admin",))
        client = Client(enforce_csrf_checks=True)
        client.force_login(user)
        _expire_studio_session(client)
        for path in (urls["host"], urls["present"]):
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 403)
                self.assertNotEqual(response.headers["Content-Type"], "application/json")
                self.assertContains(response, "Your Studio session ended", status_code=403)
                self.assertContains(response, 'action="/auth/logout/"', status_code=403)
                match = _NEXT_INPUT.search(response.content)
                self.assertIsNotNone(match)
                self.assertEqual(match.group(1), login_url_for_path(path).encode())
                self.assertIn("private", response.headers["Cache-Control"])
                self.assertIn("no-store", response.headers["Cache-Control"])
                self.assertEqual(response.headers["X-Robots-Tag"], "noindex, nofollow")
        # Nothing was authorized behind the denial: no live session, no audit.
        self.assertFalse(StaffSession.objects.filter(revoked_at__isnull=True).exists())
        self.assertFalse(AuditEvent.objects.exists())

    @override_settings(
        RUNTIME_ENVIRONMENT=RuntimeEnvironment.TEST,
        DEVELOPMENT_OWNER_LOGIN_ENABLED=True,
    )
    def test_sign_out_then_real_sign_in_restores_the_present_page(self) -> None:
        cache.clear()
        bootstrap_development_owner(
            email=OWNER_EMAIL,
            password=OWNER_PASSWORD,
            reset_password=False,
            allow_test=True,
        )
        owner = get_user_model().objects.get(email=OWNER_EMAIL)
        EmailAddress.objects.create(user=owner, email=OWNER_EMAIL, primary=True, verified=True)
        event = _make_event()
        urls = _qna_urls(event)
        login_url = login_url_for_path(urls["present"])
        client = Client(enforce_csrf_checks=True)
        client.force_login(owner)
        old_session_id = _expire_studio_session(client)
        page = client.get(urls["present"])
        self.assertEqual(page.status_code, 403)
        csrf = _CSRF_INPUT.search(page.content)
        self.assertIsNotNone(csrf)
        next_url = _NEXT_INPUT.search(page.content)
        self.assertIsNotNone(next_url)
        response = client.post(
            reverse("logout"),
            {
                "next": next_url.group(1).decode(),
                "csrfmiddlewaretoken": csrf.group(1).decode(),
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], login_url)
        self.assertNotIn("_auth_user_id", client.session)
        self.assertNotIn(SESSION_REFERENCE_KEY, client.session)
        login_page = client.get(login_url)
        self.assertEqual(login_page.status_code, 200)
        signed_in = client.post(
            login_url,
            {
                "login": OWNER_EMAIL,
                "password": OWNER_PASSWORD,
                "csrfmiddlewaretoken": client.cookies["csrftoken"].value,
            },
        )
        self.assertEqual(signed_in.status_code, 302)
        self.assertEqual(signed_in["Location"], urls["present"])
        fresh = StaffSession.objects.filter(revoked_at__isnull=True)
        self.assertEqual(fresh.count(), 1)
        self.assertNotEqual(str(fresh.get().id), old_session_id)
        self.assertEqual(client.get(urls["present"]).status_code, 200)
        self.assertEqual(client.get(urls["host"]).status_code, 200)

    def test_live_staff_session_still_renders_the_host_page(self) -> None:
        event = _make_event()
        urls = _qna_urls(event)
        user = make_studio_user(username="qna-renew-live", roles=("site_admin",))
        client = Client()
        client.force_login(user)
        self.assertEqual(client.get(urls["host"]).status_code, 200)
        self.assertEqual(client.get(urls["present"]).status_code, 200)

    def test_valid_cohost_grant_is_unchanged(self) -> None:
        event = _make_event()
        urls = _qna_urls(event)
        services.create_cohost(
            event.content_id,
            name="moderator",
            passcode="open-sesame-42",
            actor_ref="user:1",
        )
        invite, error = services.redeem_cohost(event.content_id, "moderator", "open-sesame-42")
        self.assertIsNotNone(invite, error)
        assert invite is not None
        client = Client(enforce_csrf_checks=True)
        client.cookies[security.COHOST_COOKIE] = security.new_cohost_token(
            str(invite.session_id), invite.invite_id
        )
        # A co-host has no Django session at all and is unaffected: the page
        # renders exactly as before, with no sign-in-again interstitial.
        self.assertEqual(client.get(urls["host"]).status_code, 200)
        self.assertEqual(client.get(urls["present"]).status_code, 200)
        self.assertNotContains(client.get(urls["host"]), "Sign in again")

    def test_nonstaff_visitors_keep_the_json_denial(self) -> None:
        event = _make_event()
        urls = _qna_urls(event)
        attendee = get_user_model().objects.create_user(
            username="qna-renew-attendee",
            email="qna-renew-attendee@example.invalid",
            is_active=True,
        )
        anonymous = Client().get(urls["host"])
        self.assertEqual(anonymous.status_code, 403)
        self.assertEqual(anonymous.headers["Content-Type"], "application/json")
        ordinary = Client()
        ordinary.force_login(attendee)
        response = ordinary.get(urls["host"])
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.headers["Content-Type"], "application/json")
        self.assertIn(b"A co-host grant or Studio authorization is required.", response.content)

    def test_unsafe_methods_keep_the_json_denial(self) -> None:
        event = _make_event()
        urls = _qna_urls(event)
        user = make_studio_user(username="qna-renew-post", roles=("site_admin",))
        client = Client(enforce_csrf_checks=True)
        client.force_login(user)
        session_id = _expire_studio_session(client)
        page = client.get(urls["present"])
        csrf = _CSRF_INPUT.search(page.content)
        self.assertIsNotNone(csrf)
        token = csrf.group(1).decode()
        # The same expired-staff client, on the unsafe methods: no recovery
        # page, no sign-in offer — the denial JSON is unchanged.
        response = client.post(urls["host"], HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.headers["Content-Type"], "application/json")
        self.assertNotContains(response, "Sign in again", status_code=403)
        self.assertIn(b"A co-host grant or Studio authorization is required.", response.content)
        # The question mutation adapter keeps denying the expired session
        # exactly as before: the question stays visible, no audit is written.
        participant, _token = security.new_participant()
        question = services.submit_question(
            event.content_id, text="Recovery POST denial question", participant=participant
        )
        patch_response = client.patch(
            f"{services.event_qna_path(event)}/api/questions/{question.question_id}/",
            data='{"status": "answered"}',
            content_type="application/json",
            HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(patch_response.status_code, 403)
        self.assertEqual(patch_response.headers["Content-Type"], "application/json")
        question.refresh_from_db()
        self.assertEqual(question.status, question.Status.VISIBLE)
        self.assertFalse(AuditEvent.objects.filter(action="events.qna.question_moderated").exists())
        # Nothing recovered behind the denials: no live StaffSession exists and
        # the timed-out row is the only one.
        self.assertFalse(StaffSession.objects.filter(revoked_at__isnull=True).exists())
        self.assertEqual(
            StaffSession.objects.filter(id=session_id, revoked_at__isnull=False).count(), 1
        )

    @override_settings(STUDIO_SESSION_ABSOLUTE_SECONDS=3600)
    def test_real_timed_out_session_present_offers_sign_in_again(self) -> None:
        # The reported case: the StaffSession aged past its absolute window
        # (8h in production).  The row is not revoked by the test -- the first
        # live request itself times it out, then the safe GET offers the
        # sign-in-again handoff.
        event = _make_event()
        urls = _qna_urls(event)
        user = make_studio_user(username="qna-renew-timeout", roles=("site_admin",))
        client = Client(enforce_csrf_checks=True)
        client.force_login(user)
        session_id = client.session[SESSION_REFERENCE_KEY]
        StaffSession.objects.filter(id=session_id).update(
            authenticated_at=timezone.now() - timedelta(hours=2)
        )
        response = client.get(urls["present"])
        self.assertEqual(response.status_code, 403)
        self.assertNotEqual(response.headers["Content-Type"], "application/json")
        self.assertContains(response, "Your Studio session ended", status_code=403)
        self.assertContains(response, 'action="/auth/logout/"', status_code=403)
        match = _NEXT_INPUT.search(response.content)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), login_url_for_path(urls["present"]).encode())
        # The timeout revoked the row itself; nothing was minted or renewed.
        self.assertTrue(
            StaffSession.objects.filter(id=session_id, revoked_at__isnull=False).exists()
        )
        self.assertFalse(StaffSession.objects.filter(revoked_at__isnull=True).exists())
        self.assertFalse(AuditEvent.objects.exists())


class QnaStaffSessionReferenceTests(TestCase):
    def test_missing_reference_keeps_the_plain_denial(self) -> None:
        event = _make_event()
        urls = _qna_urls(event)
        user = make_studio_user(username="qna-renew-no-ref", roles=("site_admin",))
        client = Client()
        client.force_login(user)
        store = client.session
        del store[SESSION_REFERENCE_KEY]
        store.save()
        self.assertNotIn(SESSION_REFERENCE_KEY, client.session)
        # A bare authenticated Django session with no StaffSession reference is
        # not the expiry signature: it keeps the raw denial.
        response = client.get(urls["host"])
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.headers["Content-Type"], "application/json")
