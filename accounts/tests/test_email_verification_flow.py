"""Post-signup email verification, deliverability copy, Reply-To, and 24h cleanup."""

from __future__ import annotations

import time
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from community_base.mail.models import EmailDelivery
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.views.verification_sent import (
    EMAIL_VERIFICATION_DOCS_URL,
    RESEND_COOLDOWN_SECONDS,
    RESEND_MAX_ATTEMPTS,
    VERIFICATION_SENT_SESSION_KEY,
)
from core import mail_templates
from courses.models import CourseRegistration

User = get_user_model()

FRESH_EMAIL = "verify-flow-fresh@example.invalid"
PASSWORD = "a-sufficiently-long-password-1"


class VerificationSentPageTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()

    def test_password_signup_renders_verification_sent_with_countdown_and_links(self) -> None:
        # Signup and the redirected page can sample opposite sides of a second boundary.
        with patch("accounts.views.verification_sent.time") as clock:
            clock.time.side_effect = [1_800_000_000.99, 1_800_000_001.01]
            response = self.client.post(
                "/accounts/signup/",
                {"email": FRESH_EMAIL, "password1": PASSWORD, "password2": PASSWORD},
                follow=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "One last step")
        self.assertContains(response, FRESH_EMAIL)
        self.assertContains(response, "deactivated after 24 hours")
        self.assertContains(response, f"mailto:{settings.SITE_CONTACT_EMAIL}")
        self.assertContains(response, EMAIL_VERIFICATION_DOCS_URL)
        self.assertContains(response, "Haven't received the email?")
        self.assertContains(response, 'id="resend-verification-btn"')
        self.assertContains(response, f'data-wait-seconds="{RESEND_COOLDOWN_SECONDS - 1}"')

        delivery = EmailDelivery.objects.get(
            recipient_email=FRESH_EMAIL, purpose="account-verify-email"
        )
        self.assertEqual(
            delivery.transport_options.get("reply_to"),
            [settings.SITE_CONTACT_EMAIL],
        )

    def test_resend_respects_server_cooldown_and_resends_after_window(self) -> None:
        self.client.post(
            "/accounts/signup/",
            {"email": FRESH_EMAIL, "password1": PASSWORD, "password2": PASSWORD},
        )
        self.assertEqual(
            EmailDelivery.objects.filter(
                recipient_email=FRESH_EMAIL, purpose="account-verify-email"
            ).count(),
            1,
        )

        # Immediate resend is blocked by server-side 60s cooldown.
        blocked = self.client.post(reverse("account_email_verification_sent"))
        self.assertEqual(blocked.status_code, 200)
        self.assertContains(blocked, 'data-resend-status="cooldown"')
        self.assertEqual(
            EmailDelivery.objects.filter(
                recipient_email=FRESH_EMAIL, purpose="account-verify-email"
            ).count(),
            1,
        )

        # Advance session timestamp past the 60s cooldown and clear cache cooldown.
        session = self.client.session
        state = dict(session[VERIFICATION_SENT_SESSION_KEY])
        state["sent_at"] = int(time.time()) - (RESEND_COOLDOWN_SECONDS + 5)
        session[VERIFICATION_SENT_SESSION_KEY] = state
        session.save()
        cache.clear()

        resent = self.client.post(reverse("account_email_verification_sent"))
        self.assertEqual(resent.status_code, 200)
        self.assertContains(resent, 'data-resend-status="sent"')
        self.assertEqual(
            EmailDelivery.objects.filter(
                recipient_email=FRESH_EMAIL, purpose="account-verify-email"
            ).count(),
            2,
        )

    def test_resend_enforces_hourly_rate_limit(self) -> None:
        self.client.post(
            "/accounts/signup/",
            {"email": FRESH_EMAIL, "password1": PASSWORD, "password2": PASSWORD},
        )

        for _ in range(RESEND_MAX_ATTEMPTS):
            session = self.client.session
            state = dict(session[VERIFICATION_SENT_SESSION_KEY])
            state["sent_at"] = int(time.time()) - (RESEND_COOLDOWN_SECONDS + 5)
            session[VERIFICATION_SENT_SESSION_KEY] = state
            session.save()
            # Clear only the 60s cooldown key, keeping the hourly counter intact.
            from accounts.views.verification_sent import _cooldown_cache_key

            cache.delete(_cooldown_cache_key(FRESH_EMAIL))
            response = self.client.post(reverse("account_email_verification_sent"))
            self.assertContains(response, 'data-resend-status="sent"')

        session = self.client.session
        state = dict(session[VERIFICATION_SENT_SESSION_KEY])
        state["sent_at"] = int(time.time()) - (RESEND_COOLDOWN_SECONDS + 5)
        session[VERIFICATION_SENT_SESSION_KEY] = state
        session.save()
        from accounts.views.verification_sent import _cooldown_cache_key

        cache.delete(_cooldown_cache_key(FRESH_EMAIL))
        limited = self.client.post(reverse("account_email_verification_sent"))
        self.assertContains(limited, 'data-resend-status="limit"')

    def test_unverified_signup_can_resend_until_the_account_address_is_verified(self) -> None:
        user = User.objects.create_user(username="social-v", email="social-v@example.invalid")
        user.set_unusable_password()
        user.newsletter_subscribed = False
        user.save()
        SocialAccount.objects.create(user=user, provider="google", uid="g-verif-1")
        address = EmailAddress.objects.create(
            user=user, email=user.email, verified=False, primary=True
        )

        self.client.force_login(user)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("account_welcome"),
                {
                    "next": "/courses/",
                    "onboarding": "1",
                    "certificate_name": "Nia Newcomer",
                    "country": "Germany",
                    "registration_role": CourseRegistration.Role.DATA_ANALYST,
                    "newsletter": "on",
                },
                follow=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "One last step")
        self.assertContains(response, "social-v@example.invalid")
        self.assertContains(response, EMAIL_VERIFICATION_DOCS_URL)
        self.assertContains(response, "Continue to DataTalks.Club")
        self.assertContains(response, 'href="/courses/"')

        delivery = EmailDelivery.objects.get(
            recipient_email="social-v@example.invalid", purpose="newsletter-confirm"
        )
        self.assertEqual(
            delivery.transport_options.get("reply_to"),
            [settings.SITE_CONTACT_EMAIL],
        )

        # Advance past cooldown and resend newsletter-confirm.
        session = self.client.session
        state = dict(session[VERIFICATION_SENT_SESSION_KEY])
        state["sent_at"] = int(time.time()) - (RESEND_COOLDOWN_SECONDS + 5)
        session[VERIFICATION_SENT_SESSION_KEY] = state
        session.save()
        cache.clear()

        with self.captureOnCommitCallbacks(execute=True):
            resent = self.client.post(
                reverse("account_email_verification_sent"), {"next": "/courses/"}
            )
        self.assertContains(resent, 'data-resend-status="sent"')
        self.assertEqual(
            EmailDelivery.objects.filter(
                recipient_email="social-v@example.invalid", purpose="newsletter-confirm"
            ).count(),
            2,
        )
        address.verified = True
        address.save(update_fields=["verified"])
        with self.captureOnCommitCallbacks(execute=True):
            recovered = self.client.post(
                reverse("account_email_verification_sent"), {"next": "/courses/"}
            )
        self.assertRedirects(recovered, "/courses/", fetch_redirect_response=False)
        self.assertNotIn(VERIFICATION_SENT_SESSION_KEY, self.client.session)
        user.refresh_from_db()
        self.assertTrue(user.newsletter_subscribed)
        self.assertEqual(
            EmailDelivery.objects.filter(
                recipient_email="social-v@example.invalid", purpose="newsletter-confirm"
            ).count(),
            2,
        )


class VerificationEmailDeliverabilityCopyTests(TestCase):
    def test_verification_templates_include_all_four_deliverability_steps(self) -> None:
        # Owner, 2026-12-11: the steps stay, as one plain paragraph with no
        # bold and no numbered list, and the suggested reply is "Looking
        # forward to learning".
        templates_by_key = {t.key: t for t in mail_templates.load_templates()}
        for key in (
            "account-verify-email",
            "newsletter-confirm",
            "onboarding-verify",
            "course-registration-confirmation",
        ):
            with self.subTest(template=key):
                body = templates_by_key[key].body
                self.assertIn("Not spam", body)
                self.assertIn("Promotions", body)
                self.assertIn("Primary", body)
                self.assertIn('"Looking forward to learning"', body)
                self.assertNotIn("**", body)


class DeactivateUnverifiedAccountsCommandTests(TestCase):
    def test_dry_run_default_and_apply_scope(self) -> None:
        now = timezone.now()
        old = now - timedelta(hours=30)
        recent = now - timedelta(hours=4)

        stale_unverified = User.objects.create_user(
            username="stale-unverified",
            email="stale-unverified@example.invalid",
            password=PASSWORD,
        )
        User.objects.filter(pk=stale_unverified.pk).update(date_joined=old, last_login=None)
        EmailAddress.objects.create(
            user=stale_unverified, email=stale_unverified.email, verified=False, primary=True
        )

        fresh_unverified = User.objects.create_user(
            username="fresh-unverified",
            email="fresh-unverified@example.invalid",
            password=PASSWORD,
        )
        User.objects.filter(pk=fresh_unverified.pk).update(date_joined=recent, last_login=None)
        EmailAddress.objects.create(
            user=fresh_unverified, email=fresh_unverified.email, verified=False, primary=True
        )

        verified_user = User.objects.create_user(
            username="verified-old",
            email="verified-old@example.invalid",
            password=PASSWORD,
        )
        User.objects.filter(pk=verified_user.pk).update(date_joined=old, last_login=None)
        EmailAddress.objects.create(
            user=verified_user, email=verified_user.email, verified=True, primary=True
        )

        social_user = User.objects.create_user(
            username="social-old", email="social-old@example.invalid"
        )
        User.objects.filter(pk=social_user.pk).update(date_joined=old, last_login=None)
        SocialAccount.objects.create(user=social_user, provider="google", uid="g-old-1")

        staff_user = User.objects.create_user(
            username="staff-old",
            email="staff-old@example.invalid",
            password=PASSWORD,
            is_staff=True,
        )
        User.objects.filter(pk=staff_user.pk).update(date_joined=old, last_login=None)

        # Dry run by default changes nothing.
        dry_out = StringIO()
        call_command("deactivate_unverified_accounts", stdout=dry_out)
        self.assertIn("Dry run: 1 unverified account(s)", dry_out.getvalue())
        stale_unverified.refresh_from_db()
        self.assertTrue(stale_unverified.is_active)

        # --apply deactivates only stale_unverified.
        apply_out = StringIO()
        call_command("deactivate_unverified_accounts", "--apply", stdout=apply_out)
        self.assertIn("Deactivated 1 unverified account(s)", apply_out.getvalue())

        stale_unverified.refresh_from_db()
        fresh_unverified.refresh_from_db()
        verified_user.refresh_from_db()
        social_user.refresh_from_db()
        staff_user.refresh_from_db()

        self.assertFalse(stale_unverified.is_active)
        self.assertTrue(fresh_unverified.is_active)
        self.assertTrue(verified_user.is_active)
        self.assertTrue(social_user.is_active)
        self.assertTrue(staff_user.is_active)
