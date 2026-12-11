"""Tests for the safe allowlisted test-account reset service and staff API."""

from __future__ import annotations

import json
from datetime import timedelta

from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount, SocialApp, SocialToken
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import Token, UserSession
from accounts.services.account_reset import is_allowlisted_test_email
from api.tests.staff_credentials import issue_staff_bearer
from management_auth.models import APIPrincipal
from management_auth.services import create_principal

User = get_user_model()
RESET_URL = "/api/accounts/reset-test-user/"


class TestAccountAllowlistTests(TestCase):
    def test_default_allowlist_and_plus_test_aliases(self) -> None:
        self.assertTrue(is_allowlisted_test_email("orin.vale.ops@gmail.com"))
        self.assertTrue(is_allowlisted_test_email("  ORIN.VALE.OPS@Gmail.Com "))
        self.assertTrue(is_allowlisted_test_email("orin.vale.ops+test@gmail.com"))
        self.assertTrue(is_allowlisted_test_email("orin.vale.ops+test-login-1@gmail.com"))
        self.assertTrue(is_allowlisted_test_email("orin+test@datatalks.club"))
        self.assertTrue(is_allowlisted_test_email("orin+test-login-1@datatalks.club"))
        self.assertTrue(is_allowlisted_test_email("alexey+test@datatalks.club"))
        self.assertTrue(is_allowlisted_test_email("alexey+test_oauth@datatalks.club"))

        # Main accounts and non-+test aliases are strictly rejected.
        self.assertFalse(is_allowlisted_test_email("orin@datatalks.club"))
        self.assertFalse(is_allowlisted_test_email("alexey@datatalks.club"))
        self.assertFalse(is_allowlisted_test_email("orin.vale.ops+other@gmail.com"))
        self.assertFalse(is_allowlisted_test_email("alexey+other@datatalks.club"))
        self.assertFalse(is_allowlisted_test_email("learner@example.com"))
        self.assertFalse(is_allowlisted_test_email(""))
        self.assertFalse(is_allowlisted_test_email("not-an-email"))

    @override_settings(TEST_ACCOUNT_RESET_ALLOWLIST=("qa-bot@datatalks.club",))
    def test_settings_allowlist_extension(self) -> None:
        self.assertTrue(is_allowlisted_test_email("qa-bot@datatalks.club"))
        self.assertFalse(is_allowlisted_test_email("someone-else@datatalks.club"))


class TestAccountResetAPITests(TestCase):
    def setUp(self) -> None:
        self.operator = User.objects.create_user(
            username="ops_admin",
            email="ops_admin@datatalks.club",
            password="test-password-123",
            is_staff=True,
        )
        self.staff_auth = issue_staff_bearer(self.operator)

    def _post(
        self,
        payload: dict[str, object],
        *,
        auth: str | None = None,
    ):
        headers = {"Authorization": auth} if auth is not None else None
        return self.client.post(
            RESET_URL,
            data=json.dumps(payload),
            content_type="application/json",
            headers=headers,
        )

    def test_wipes_allowlisted_test_user_and_related_records_idempotently(self) -> None:
        test_user = User.objects.create_user(
            username="orin_test",
            email="orin.vale.ops@gmail.com",
            password="test-password-123",
        )
        EmailAddress.objects.create(
            user=test_user,
            email="orin.vale.ops@gmail.com",
            verified=True,
            primary=True,
        )
        app = SocialApp.objects.create(
            provider="google",
            name="Google",
            client_id="client-id",
            secret="secret",
        )
        social = SocialAccount.objects.create(
            user=test_user,
            provider="google",
            uid="google-orin-123",
        )
        SocialToken.objects.create(
            app=app,
            account=social,
            token="oauth-access-token",
        )
        Token.objects.create(user=test_user)

        # Active session + UserSession mapping
        session = Session.objects.create(
            session_key="s" * 32,
            session_data="encoded-session-data",
            expire_date=timezone.now() + timedelta(days=1),
        )
        UserSession.objects.create(user=test_user, session_key=session.session_key)

        # Event registration + reminder
        Event = apps.get_model("events", "Event")
        EventRegistration = apps.get_model("events", "EventRegistration")
        EventReminder = apps.get_model("events", "EventReminder")
        event = Event.objects.create(
            slug="test-reset-event",
            title="Test Reset Event",
            start_datetime=timezone.now() + timedelta(days=5),
            end_datetime=timezone.now() + timedelta(days=5, hours=1),
        )
        reg = EventRegistration.objects.create(
            event=event,
            user=test_user,
            original_email="orin.vale.ops@gmail.com",
            normalized_email="orin.vale.ops@gmail.com",
            display_name="Orin",
        )
        EventReminder.objects.create(
            registration=reg,
            registration_version=reg.version,
            interval="24h",
            scheduled_for=timezone.now() + timedelta(days=4),
        )

        # Onboarding records + Slack application + EventRegistrantIdentity
        EntranceAnswers = apps.get_model("onboarding", "EntranceAnswers")
        PendingIntent = apps.get_model("onboarding", "PendingIntent")
        SlackApplication = apps.get_model("slack_access", "Application")
        EventRegistrantIdentity = apps.get_model("event_registrants", "EventRegistrantIdentity")
        EntranceAnswers.objects.create(
            user=test_user,
            who="Engineer",
            answered_at=timezone.now(),
        )
        PendingIntent.objects.create(
            action="slack",
            email="orin.vale.ops@gmail.com",
            email_normalized="orin.vale.ops@gmail.com",
            user=test_user,
            token_hash="h" * 64,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        SlackApplication.objects.create(user=test_user, who="Engineer")
        registrant_identity = EventRegistrantIdentity.objects.create(
            account=test_user,
            normalized_email=None,
        )

        response = self._post({"email": "orin.vale.ops@gmail.com"}, auth=self.staff_auth)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertTrue(body["deleted"])
        self.assertEqual(body["reason"], "deleted")
        self.assertEqual(body["email"], "orin.vale.ops@gmail.com")
        self.assertEqual(body["deleted_user_ids"], [test_user.pk])
        self.assertGreaterEqual(body["deleted_counts"].get("accounts.User", 0), 1)
        self.assertEqual(body["deleted_counts"].get("account.EmailAddress"), 1)
        self.assertEqual(body["deleted_counts"].get("socialaccount.SocialAccount"), 1)
        self.assertEqual(body["deleted_counts"].get("socialaccount.SocialToken"), 1)
        self.assertEqual(body["deleted_counts"].get("events.EventRegistration"), 1)
        self.assertEqual(body["deleted_counts"].get("onboarding.PendingIntent"), 1)
        self.assertEqual(body["deleted_counts"].get("sessions.Session"), 1)
        self.assertEqual(body["deleted_counts"].get("event_registrants.EventRegistrantIdentity"), 1)

        # Verify zero stray records remain for the test user.
        self.assertFalse(User.objects.filter(pk=test_user.pk).exists())
        self.assertFalse(
            EmailAddress.objects.filter(email__iexact="orin.vale.ops@gmail.com").exists()
        )
        self.assertFalse(SocialAccount.objects.filter(uid="google-orin-123").exists())
        self.assertFalse(SocialToken.objects.filter(token="oauth-access-token").exists())
        self.assertFalse(Session.objects.filter(session_key=session.session_key).exists())
        self.assertFalse(UserSession.objects.filter(user_id=test_user.pk).exists())
        self.assertFalse(
            EventRegistration.objects.filter(normalized_email="orin.vale.ops@gmail.com").exists()
        )
        self.assertFalse(
            PendingIntent.objects.filter(email_normalized="orin.vale.ops@gmail.com").exists()
        )
        self.assertFalse(SlackApplication.objects.filter(user_id=test_user.pk).exists())
        self.assertFalse(EventRegistrantIdentity.objects.filter(pk=registrant_identity.pk).exists())

        # Repeat call is idempotent and returns not_found cleanly.
        repeat = self._post({"email": "orin.vale.ops@gmail.com"}, auth=self.staff_auth)
        self.assertEqual(repeat.status_code, 200, repeat.content)
        self.assertEqual(
            repeat.json(),
            {
                "email": "orin.vale.ops@gmail.com",
                "deleted": False,
                "reason": "not_found",
                "deleted_user_ids": [],
                "deleted_counts": {},
                "unlinked_counts": {},
            },
        )

    def test_rejects_non_allowlisted_real_user(self) -> None:
        learner = User.objects.create_user(
            username="real_learner",
            email="learner@example.com",
            password="test-password-123",
        )
        response = self._post({"email": "learner@example.com"}, auth=self.staff_auth)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "email_not_allowlisted")
        self.assertTrue(User.objects.filter(pk=learner.pk).exists())

        main_orin = User.objects.create_user(
            username="orin_main",
            email="orin@datatalks.club",
            password="test-password-123",
        )
        orin_resp = self._post({"email": "orin@datatalks.club"}, auth=self.staff_auth)
        self.assertEqual(orin_resp.status_code, 403)
        self.assertEqual(orin_resp.json()["code"], "email_not_allowlisted")
        self.assertTrue(User.objects.filter(pk=main_orin.pk).exists())

    def test_rejects_staff_and_superuser_even_if_allowlisted(self) -> None:
        staff_orin = User.objects.create_user(
            username="staff_orin",
            email="orin.vale.ops@gmail.com",
            password="test-password-123",
            is_staff=True,
        )
        response = self._post({"email": "orin.vale.ops@gmail.com"}, auth=self.staff_auth)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "protected_account")
        self.assertTrue(User.objects.filter(pk=staff_orin.pk).exists())

        staff_orin.is_staff = False
        staff_orin.is_superuser = True
        staff_orin.save(update_fields=["is_staff", "is_superuser"])
        response2 = self._post({"email": "orin.vale.ops@gmail.com"}, auth=self.staff_auth)
        self.assertEqual(response2.status_code, 403)
        self.assertEqual(response2.json()["code"], "protected_account")
        self.assertTrue(User.objects.filter(pk=staff_orin.pk).exists())

    def test_rejects_user_linked_to_api_principal(self) -> None:
        orin = User.objects.create_user(
            username="orin_principal",
            email="orin.vale.ops@gmail.com",
            password="test-password-123",
        )
        create_principal(
            kind=APIPrincipal.Kind.HUMAN,
            name="orin-principal",
            identity_snapshot="orin-principal",
            user=orin,
        )
        response = self._post({"email": "orin.vale.ops@gmail.com"}, auth=self.staff_auth)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "protected_account")
        self.assertTrue(User.objects.filter(pk=orin.pk).exists())

    def test_rejects_unauthenticated_and_non_staff_callers(self) -> None:
        # Unauthenticated
        unauth = self._post({"email": "orin.vale.ops@gmail.com"})
        self.assertEqual(unauth.status_code, 401)

        # Legacy learner token (non-staff)
        learner = User.objects.create_user(
            username="regular_user",
            email="regular@example.com",
            password="test-password-123",
        )
        learner_token = Token.objects.create(user=learner)
        non_staff = self._post(
            {"email": "orin.vale.ops@gmail.com"},
            auth=f"Token {learner_token.key}",
        )
        self.assertEqual(non_staff.status_code, 403)
        self.assertEqual(non_staff.json()["code"], "staff_token_required")
