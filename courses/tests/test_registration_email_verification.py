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

from course_management.package_mail import send_registration_confirmation_mail
from courses.models import CourseRegistration
from courses.tests.registration_campaign_base import RegistrationCampaignBase
from onboarding.tests.helpers import answered_member

CONFIRM_LINK_PATTERN = re.compile(r"/accounts/confirm-email/([-:\w]+)/")


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class RegistrationConfirmationVerifyEmailMailTests(RegistrationCampaignBase):
    def test_an_unverified_member_confirms_through_the_onboarding_link(self):
        # Issue #670: a member whose account address is not verified answers
        # the questionnaire and gets the onboarding link at that address; its
        # click verifies the account address and registers, with one email.
        user = self.create_signed_user()
        self.client.force_login(answered_member(user, verify=False))

        response = self.client.post(self.campaign_url(), self.blank_optional_logged_in_payload())
        self.assertEqual(response["Location"], "/onboarding/course/")
        self.client.post("/onboarding/course/", {"about_me": "B"})
        self.assertFalse(CourseRegistration.objects.exists())
        delivery = EmailDelivery.objects.get(template_key="onboarding-verify")
        self.assertEqual(delivery.recipient_email, user.email)
        link = re.search(r"/onboarding/confirm/[^/]+/", delivery.context_data["confirm_url"])
        assert link is not None
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(link.group(0))
        self.assertTrue(EmailAddress.objects.get(user=user, email__iexact=user.email).verified)
        self.assertTrue(CourseRegistration.objects.get().email_confirmed)
        self.assertFalse(
            EmailDelivery.objects.filter(template_key="course-registration-confirmation").exists()
        )

    def test_verified_account_registers_without_a_confirmation_email(self):
        user = self.create_signed_user()
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        self.client.force_login(answered_member(user))

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.campaign_url(), self.blank_optional_logged_in_payload())

        registration = CourseRegistration.objects.get(user=user)
        self.assertTrue(registration.email_confirmed)
        self.assertFalse(registration.email_confirmation_token)
        self.assertFalse(
            EmailDelivery.objects.filter(
                template_key__in=["course-registration-confirmation", "onboarding-verify"]
            ).exists()
        )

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
        registration.email_confirmation_token = "token-1"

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

    def test_the_screen_shows_a_verified_registrant_as_registered(self):
        user = self.create_signed_user()
        self.client.force_login(answered_member(user))

        response = self.client.post(
            self.campaign_url(), self.blank_optional_logged_in_payload(), follow=True
        )

        self.assertContains(response, "registered for")
        self.assertNotContains(response, "Check your inbox to finish registering")
        self.assertNotContains(response, "MUST click the confirmation link")

    def test_returning_verified_member_finishes_an_older_pending_registration(self):
        from courses.registration_confirmation import issue_confirmation_token

        user = self.create_signed_user()
        registration = CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.course,
            user=user,
            email=user.email,
            name="Signed Student",
        )
        issue_confirmation_token(registration)
        self.client.force_login(answered_member(user))

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.get(self.campaign_url())

        registration.refresh_from_db()
        self.assertTrue(registration.email_confirmed)
        self.assertContains(response, "You are already registered")
        self.assertNotContains(response, "Check your inbox to finish registering")
        self.assertFalse(
            EmailDelivery.objects.filter(
                template_key__in=["course-registration-confirmation", "onboarding-verify"]
            ).exists()
        )

    def test_the_screen_has_no_what_to_do_next_rows(self):
        user = self.create_signed_user()
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        self.client.force_login(answered_member(user))

        response = self.client.post(
            self.campaign_url(), self.blank_optional_logged_in_payload(), follow=True
        )

        self.assertNotContains(response, "What to do next")
        self.assertNotContains(response, "Tweet about it")
        self.assertNotContains(response, "Subscribe on YouTube")

    def test_revisiting_while_registered_shows_the_registered_state(self):
        user = self.create_registered_course_user()
        self.client.force_login(answered_member(user))

        response = self.client.get(self.campaign_url())

        self.assertContains(response, "You are already registered")
        self.assertNotContains(response, "One last step: verify your email")

    def test_clicking_the_emailed_link_verifies_and_the_screen_acknowledges_it(self):
        user = self.create_signed_user()
        self.client.force_login(answered_member(user, verify=False))

        self.client.post(self.campaign_url(), self.blank_optional_logged_in_payload())
        self.client.post("/onboarding/course/", {"about_me": "B"})
        delivery = EmailDelivery.objects.get(template_key="onboarding-verify")
        link = re.search(r"/onboarding/confirm/[^/]+/", delivery.context_data["confirm_url"])
        assert link is not None
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(link.group(0))

        address = EmailAddress.objects.get(user=user, email__iexact=user.email)
        self.assertTrue(address.verified)
        registration = CourseRegistration.objects.get()
        self.assertTrue(registration.email_confirmed)

        response = self.client.get(self.campaign_url())
        self.assertNotContains(response, "Check your inbox to finish registering")
        self.assertContains(response, "registered for")
        self.assertNotContains(response, "One last step: verify your email")
