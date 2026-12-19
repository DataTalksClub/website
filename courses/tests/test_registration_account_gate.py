"""Course registration for people who have an account, and for people who don't.

Owner decision 2026-12-06 (spec 04 "Registration flow"): a person without an
account registers with one form -- email, profile, newsletter box -- and the
emailed link finishes it, so no anonymous ``CourseRegistration`` exists before
the address is confirmed; a signed-in member is shown what the account already
knows instead of being asked for it again.

The newsletter consent ruling of 2026-09-02 (§8.4, §13-Q1) holds for anyone
without a recorded decision, signed in or not: required to tick, never
pre-ticked, never carried over from a previous registration.
"""

from django.test import override_settings
from django.urls import reverse

from accounts.models import User
from courses.models import CourseRegistration
from courses.models.pending_registration import PendingCourseRegistration
from courses.tests.registration_campaign_base import RegistrationCampaignBase
from onboarding.tests.helpers import answered_member


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class RegistrationAccountGateTests(RegistrationCampaignBase):
    def test_anonymous_visitor_gets_the_one_form_with_a_sign_in_link(self):
        response = self.client.get(self.campaign_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-registration-state="new_visitor"')
        self.assertContains(response, 'name="email"')
        self.assertContains(response, 'name="name"')
        self.assertContains(response, 'name="accepted_newsletter"')
        self.assertContains(response, "Already have an account?")

    def test_the_form_keeps_the_campaign_marketing_visible(self):
        response = self.client.get(self.campaign_url())

        self.assertContains(response, "LLM Zoomcamp")
        self.assertContains(response, "Build useful apps")

    def test_sign_in_returns_the_visitor_to_the_registration_section(self):
        campaign_url = self.campaign_url()

        response = self.client.get(campaign_url)

        login_url = reverse("login")
        self.assertContains(response, f"{login_url}?next={campaign_url}")

    def test_an_anonymous_post_registers_nobody_until_the_link_is_confirmed(self):
        response = self.client.post(self.campaign_url(), self.registration_payload())

        # The onboarding questionnaire comes next (issue #670); nothing is
        # stored for the course before its emailed link is confirmed.
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/onboarding/course/")
        self.assertEqual(CourseRegistration.objects.count(), 0)
        self.assertEqual(PendingCourseRegistration.objects.count(), 0)

    @override_settings(REGISTRATION_REQUIRES_ACCOUNT=False)
    def test_turning_the_gate_off_restores_the_anonymous_form(self):
        response = self.client.get(self.campaign_url())

        self.assertContains(response, 'data-registration-state="anonymous_form"')
        self.assertContains(response, 'name="accepted_newsletter"')


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class RegistrationFinalStepTests(RegistrationCampaignBase):
    def blank_profile_user(self):
        return User.objects.create_user(
            username="blank-profile",
            email="blank-profile@example.com",
            password="test",
        )

    def test_a_known_profile_is_not_asked_for_again(self):
        user = self.create_signed_user()
        self.client.force_login(answered_member(user))

        response = self.client.get(self.campaign_url())

        self.assertContains(response, "Registering as")
        self.assertContains(response, "Signed Student")
        self.assertContains(response, "signed@example.com")
        for name in ("name", "country", "role", "company_name"):
            self.assertNotContains(response, f'name="{name}"')

    def test_the_email_is_never_editable_and_the_escape_hatch_stays(self):
        user = self.create_signed_user()
        self.client.force_login(answered_member(user))

        response = self.client.get(self.campaign_url())

        self.assertNotContains(response, 'name="email"')
        self.assertContains(response, "Not you?")
        self.assertContains(response, reverse("account_logout"))

    def test_missing_details_are_asked_inline(self):
        user = self.blank_profile_user()
        self.client.force_login(answered_member(user))

        response = self.client.get(self.campaign_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="country"')

    def test_registering_copies_the_profile_onto_the_registration(self):
        user = self.create_signed_user()
        self.client.force_login(answered_member(user))

        response = self.client.post(
            self.campaign_url(),
            {"email": "ignored@example.com", "accepted_newsletter": "on"},
        )

        self.assertEqual(response.status_code, 302)
        registration = CourseRegistration.objects.get()
        self.assertEqual(registration.user, user)
        self.assertEqual(registration.name, "Signed Student")
        self.assertEqual(registration.country, "Canada")
        self.assertEqual(registration.region, "North America")
        self.assertEqual(registration.role, CourseRegistration.Role.DATA_SCIENTIST)

    def test_an_unverified_member_is_asked_to_check_the_inbox(self):
        user = self.create_signed_user()
        self.client.force_login(answered_member(user, verify=False))

        entrance = self.client.post(
            self.campaign_url(),
            {"email": "ignored@example.com", "accepted_newsletter": "on"},
        )
        self.assertEqual(entrance["Location"], "/onboarding/course/")
        response = self.client.post(
            entrance["Location"],
            {"about_me": "I want to learn data engineering."},
            follow=True,
        )

        self.assertContains(response, "Check your email")
        self.assertNotContains(response, "Go to your home")
        self.assertFalse(CourseRegistration.objects.exists())

    def test_an_already_registered_member_sees_the_registered_state(self):
        user = self.create_registered_course_user()
        self.client.force_login(answered_member(user))

        response = self.client.get(self.campaign_url())

        self.assertContains(response, "You are already registered")
        self.assertContains(response, "Go to the course")

    def test_consent_is_still_required_and_still_arrives_unticked(self):
        user = self.create_signed_user()
        self.client.force_login(answered_member(user))

        rendered = self.client.get(self.campaign_url())

        body = rendered.content.decode()
        consent = body[body.index('name="accepted_newsletter"') - 40 :][:200]
        self.assertNotIn("checked", consent.split(">")[0])

        response = self.client.post(
            self.campaign_url(),
            {"email": "ignored@example.com"},
            follow=True,
        )

        self.assertContains(response, "This field is required.")
        self.assertEqual(CourseRegistration.objects.count(), 0)
