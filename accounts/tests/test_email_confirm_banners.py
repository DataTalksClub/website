"""Tests for the site-wide email confirmation banner and outgoing-email notice banner."""

from __future__ import annotations

from community_base.mail.backends.ses_local import render_delivery
from community_base.mail.models import EmailDelivery
from django.conf import settings
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from core.mail_context import resolve_mail_context
from course_management.package_mail import send_package_mail


class SiteWideEmailConfirmBannerTests(TestCase):
    def test_hidden_for_anonymous_visitor(self) -> None:
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "email-confirm-banner")
        self.assertNotContains(
            response, "Confirm your email to keep receiving course updates and the newsletter."
        )

    def test_hidden_for_confirmed_member(self) -> None:
        user = User.objects.create_user(
            username="confirmed-banner",
            email="confirmed-banner@example.invalid",
            newsletter_subscribed=True,
        )
        self.client.force_login(user)
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "email-confirm-banner")

    def test_shown_for_signed_in_unconfirmed_member_and_hidden_on_confirm_email_page(self) -> None:
        user = User.objects.create_user(
            username="pending-banner",
            email="pending-banner@example.invalid",
            newsletter_subscribed=False,
            newsletter_confirmation_sent_at=timezone.now(),
        )
        self.client.force_login(user)

        home = self.client.get(reverse("home"))
        self.assertEqual(home.status_code, 200)
        self.assertContains(home, "email-confirm-banner")
        self.assertContains(
            home, "Confirm your email to keep receiving course updates and the newsletter."
        )
        self.assertContains(home, reverse("account_email_verification_sent"))
        self.assertContains(home, "Resend confirmation email")
        self.assertContains(home, "/docs/general/email-verification/")
        self.assertContains(home, "Haven't received it?")

        confirm_page = self.client.get(reverse("account_email_verification_sent"))
        self.assertEqual(confirm_page.status_code, 200)
        self.assertNotContains(confirm_page, 'class="email-confirm-banner"')


@override_settings(
    COMMUNITY_BASE={
        **settings.COMMUNITY_BASE,
        "JOBS_BACKEND": "sync",
        "MAIL_BACKEND": "memory",
    }
)
class OutgoingEmailUnconfirmedBannerTests(TestCase):
    def _send_and_render(self, *, purpose: str, user: User, context: dict, key: str):
        delivery = send_package_mail(
            purpose=purpose,
            to=user.email,
            context=context,
            idempotency_key=key,
            category="email_course_updates",
            user=user,
        )
        resolved = resolve_mail_context(delivery=delivery, context=delivery.context_data)
        return delivery, resolved, render_delivery(delivery, resolved)

    def test_injected_in_html_and_plain_text_for_unconfirmed_user_on_non_verification_mail(
        self,
    ) -> None:
        user = User.objects.create_user(
            username="unconfirmed-mail",
            email="unconfirmed-mail@example.invalid",
            newsletter_subscribed=False,
            newsletter_confirmation_sent_at=timezone.now(),
        )
        _, resolved, rendered = self._send_and_render(
            purpose="course-registered",
            user=user,
            context={
                "course_title": "ML Zoomcamp",
                "course_url": "https://datatalks.club/courses/ml-zoomcamp",
                "start_date": "September 2026",
                "requires_approval": False,
                "notify_only": False,
                "slack_url": "https://datatalks.club/slack",
            },
            key="test-unconfirmed-banner:1",
        )
        confirm_url = resolved.get("unconfirmed_email_confirm_url", "")
        self.assertIn("/accounts/newsletter/confirm/?token=", confirm_url)
        self.assertIn("Your email is not confirmed yet.", rendered.html)
        self.assertIn(confirm_url, rendered.html)
        self.assertIn("Confirm your email", rendered.html)
        self.assertIn("Your email is not confirmed yet.", rendered.plain_text)
        self.assertIn(confirm_url, rendered.plain_text)

    def test_omitted_for_confirmed_user(self) -> None:
        user = User.objects.create_user(
            username="confirmed-mail",
            email="confirmed-mail@example.invalid",
            newsletter_subscribed=True,
        )
        _, resolved, rendered = self._send_and_render(
            purpose="course-registered",
            user=user,
            context={
                "course_title": "ML Zoomcamp",
                "course_url": "https://datatalks.club/courses/ml-zoomcamp",
                "start_date": "September 2026",
                "requires_approval": False,
                "notify_only": False,
                "slack_url": "https://datatalks.club/slack",
            },
            key="test-confirmed-banner:1",
        )
        self.assertNotIn("unconfirmed_email_confirm_url", resolved)
        self.assertNotIn("Your email is not confirmed yet.", rendered.html)
        self.assertNotIn("Your email is not confirmed yet.", rendered.plain_text)

    def test_omitted_on_verification_emails_themselves(self) -> None:
        user = User.objects.create_user(
            username="verify-mail",
            email="verify-mail@example.invalid",
            newsletter_subscribed=False,
            newsletter_confirmation_sent_at=timezone.now(),
        )
        for purpose, ctx in (
            ("newsletter-confirm", {"confirm_url": "https://datatalks.club/c/1"}),
            ("account-verify-email", {"activate_url": "https://datatalks.club/a/1"}),
            (
                "onboarding-verify",
                {
                    "action_title": "register for ML Zoomcamp",
                    "confirm_url": "https://datatalks.club/o/1",
                },
            ),
            (
                "course-registration-confirmation",
                {
                    "course_title": "ML Zoomcamp",
                    "course_url": "https://datatalks.club/courses/ml-zoomcamp",
                    "start_date": "",
                    "campaign_title": "ML Zoomcamp",
                    "profile_url": "https://datatalks.club/profile",
                    "confirmation_url": "https://datatalks.club/confirm/1",
                    "verify_email_prompt": "",
                    "requires_approval": False,
                    "notify_only": False,
                    "suggested_courses": "",
                },
            ),
        ):
            with self.subTest(purpose=purpose):
                _, resolved, rendered = self._send_and_render(
                    purpose=purpose,
                    user=user,
                    context=ctx,
                    key=f"test-exempt-banner:{purpose}",
                )
                self.assertNotIn("unconfirmed_email_confirm_url", resolved)
                self.assertNotIn("Your email is not confirmed yet.", rendered.html)
                self.assertNotIn("Your email is not confirmed yet.", rendered.plain_text)
        self.assertEqual(EmailDelivery.objects.count(), 4)
