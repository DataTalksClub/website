"""Registration-scoped email verification: a pragmatic slice of #243.

The full member email-verification design (#243) is blocked on a
``MemberProfile`` model (#248) and the durable ``EmailDelivery``/Relay job
pipeline (#49). Neither is needed to ask a course registrant to verify their
account's email: this slice reuses allauth's own ``EmailAddress`` model and
confirm-email route (already wired at ``accounts/confirm-email/<key>/``) and
folds the ask into the one confirmation email
``course_management.package_mail.send_registration_confirmation_mail``
already sends, rather than a second send or new machinery.

Covers, per `_docs/design/specs/signed-in-home.md` §8.2's "One final step"
neighbour, the "You are registered" screen
(`courses/templates/courses/_registration_done.html`): the confirmation
email queues a verify prompt exactly when the registering account's email
is not yet verified, the screen shows the reminder while unverified, and
both drop it once the account's ``EmailAddress`` is marked verified —
including through the real emailed link.
"""

import re

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.test import override_settings
from django.urls import reverse

from course_management.package_mail import send_registration_confirmation_mail
from courses.models import CourseRegistration
from courses.tests.registration_campaign_base import RegistrationCampaignBase

CONFIRM_LINK_PATTERN = re.compile(r"/accounts/confirm-email/([-:\w]+)/")


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class RegistrationConfirmationVerifyEmailMailTests(RegistrationCampaignBase):
    def test_registering_with_an_unverified_account_queues_a_verify_prompt(self):
        user = self.create_signed_user()
        self.client.force_login(user)

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.campaign_url(), self.blank_optional_logged_in_payload())

        delivery = EmailDelivery.objects.get(template_key="course-registration-confirmation")
        prompt = delivery.context_data["verify_email_prompt"]
        self.assertIn("One last step: verify your email", prompt)
        self.assertIn("so we can email you when the course starts", prompt)
        match = CONFIRM_LINK_PATTERN.search(prompt)
        self.assertIsNotNone(match, prompt)
        address = EmailAddress.objects.get(user=user, email__iexact=user.email)
        self.assertFalse(address.verified)

    def test_verified_account_still_sends_confirmation_without_account_verify_prompt(self):
        user = self.create_signed_user()
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        self.client.force_login(user)

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.campaign_url(), self.blank_optional_logged_in_payload())

        # Every registration requires clicking its confirmation email link
        # (t4344u), even when the account email is already verified by OAuth;
        # the extra account-level verify-email prompt stays empty.
        delivery = EmailDelivery.objects.get(template_key="course-registration-confirmation")
        self.assertEqual(delivery.context_data["verify_email_prompt"], "")
        self.assertFalse(CourseRegistration.objects.get().email_confirmed)

    def test_a_registration_with_no_account_has_no_account_to_verify(self):
        # `CourseRegistration.user` is nullable (the un-gated anonymous path,
        # `REGISTRATION_REQUIRES_ACCOUNT=False`, still writes rows with no
        # user). Built directly here rather than through that path, since
        # this class needs the gate on for its other cases.
        registration = CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.course,
            email="anonymous@example.com",
            name="Anonymous Student",
            accepted_newsletter=True,
        )
        self.assertIsNone(registration.user_id)

        with self.captureOnCommitCallbacks(execute=True):
            send_registration_confirmation_mail(registration)

        delivery = EmailDelivery.objects.get()
        self.assertEqual(delivery.context_data["verify_email_prompt"], "")


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class RegistrationConfirmationVerifyEmailScreenTests(RegistrationCampaignBase):
    """The registered state is short (owner decision 2026-12-06).

    The verify-your-email reminder lives in the confirmation email; the page
    says "check your inbox" while the registration waits for its link, and the
    old "what to do next" rows (Slack, Tweet, YouTube) are gone.
    """

    def test_the_screen_asks_an_unverified_registrant_to_check_the_inbox(self):
        user = self.create_signed_user()
        self.client.force_login(user)

        response = self.client.post(
            self.campaign_url(), self.blank_optional_logged_in_payload(), follow=True
        )

        self.assertContains(response, "Check your inbox to finish registering")
        self.assertContains(response, "MUST click the confirmation link")
        self.assertNotContains(response, "One last step: verify your email")

    def test_the_screen_asks_a_verified_registrant_to_confirm_registration_email(self):
        user = self.create_signed_user()
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        self.client.force_login(user)

        response = self.client.post(
            self.campaign_url(), self.blank_optional_logged_in_payload(), follow=True
        )

        self.assertContains(response, "Check your inbox to finish registering")
        self.assertContains(response, "MUST click the confirmation link")

    def test_the_screen_has_no_what_to_do_next_rows(self):
        user = self.create_signed_user()
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        self.client.force_login(user)

        response = self.client.post(
            self.campaign_url(), self.blank_optional_logged_in_payload(), follow=True
        )

        self.assertNotContains(response, "What to do next")
        self.assertNotContains(response, "Tweet about it")
        self.assertNotContains(response, "Subscribe on YouTube")

    def test_revisiting_while_registered_shows_the_registered_state(self):
        user = self.create_registered_course_user()
        self.client.force_login(user)

        response = self.client.get(self.campaign_url())

        self.assertContains(response, "You are already registered")
        self.assertNotContains(response, "One last step: verify your email")

    def test_clicking_the_emailed_link_verifies_and_the_screen_acknowledges_it(self):
        user = self.create_signed_user()
        self.client.force_login(user)

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.campaign_url(), self.blank_optional_logged_in_payload())
        delivery = EmailDelivery.objects.get(template_key="course-registration-confirmation")
        match = CONFIRM_LINK_PATTERN.search(delivery.context_data["verify_email_prompt"])
        assert match is not None
        key = match.group(1)

        confirm_response = self.client.post(reverse("account_confirm_email", args=[key]))
        self.assertIn(confirm_response.status_code, (200, 302))

        address = EmailAddress.objects.get(user=user, email__iexact=user.email)
        self.assertTrue(address.verified)

        # The account link is one of our confirmation links: it proves the
        # address, so the registration waiting on it is confirmed too and the
        # registration link has nothing left to do (intake 196ce58e).
        registration = CourseRegistration.objects.get()
        self.assertTrue(registration.email_confirmed)
        confirm_url = reverse(
            "registration_confirm",
            kwargs={"token": registration.email_confirmation_token},
        )
        self.assertContains(self.client.get(confirm_url), "already confirmed")

        response = self.client.get(self.campaign_url())
        self.assertNotContains(response, "Check your inbox to finish registering")
        self.assertContains(response, "registered for")
        self.assertNotContains(response, "One last step: verify your email")
