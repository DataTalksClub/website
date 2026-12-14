"""The learner-profile gate in front of course registration.

No profile -> profile form -> registration; a stale profile -> the "still up
to date?" review; a fresh profile -> straight to registration; the 180-day
boundary; ``next=`` safety; the cohort-enrollment gate; post-signup
onboarding; immediate confirmation for a verified account email; and the
per-course questions (none for an open course, the application for MediaGen).
"""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.contrib.messages.middleware import MessageMiddleware
from django.contrib.sessions.middleware import SessionMiddleware
from django.http import HttpResponse
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.auth import AccountAdapter
from accounts.models import User
from courses.genmedia_policy import CAMPAIGN_SLUG as GENMEDIA_SLUG
from courses.models import Cohort, CourseRegistration, RegistrationCampaign
from courses.models.learner_profile import LearnerProfile
from courses.services.learner_profile_gate import (
    GATE_MISSING,
    GATE_OK,
    GATE_STALE,
    profile_gate_state,
)
from onboarding.tests.helpers import answered_member

COMPLETE_PROFILE = {
    "certificate_name": "Ada Learner",
    "country": "Germany",
    "region": "Europe",
    "registration_role": CourseRegistration.Role.DATA_ENGINEER,
    "company_name": "Acme Data",
}


def _query(url: str) -> dict:
    return {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}


@override_settings(
    REGISTRATION_REQUIRES_ACCOUNT=True,
    LEARNER_PROFILE_CONFIRMATION_MAX_AGE_DAYS=180,
    # The standalone campaign page renders the same registration section the
    # course page hosts; these tests read it there.
    REGISTRATION_ON_COURSE_PAGE=False,
)
class LearnerProfileGateTestBase(TestCase):
    def setUp(self):
        mx = patch(
            "courses.email_validation._mx_records_for_domain",
            return_value=[SimpleNamespace(exchange="mx.example.net.", preference=10)],
        )
        mx.start()
        self.addCleanup(mx.stop)
        self.cohort = Cohort.objects.create(
            slug="gate-zoomcamp-2026", title="Gate Zoomcamp 2026", description="x"
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="gate-zoomcamp",
            title="Gate Zoomcamp",
            current_course=self.cohort,
        )
        self.user = User.objects.create_user(
            username="gate-learner", email="gate-learner@example.com", password="pw-123456789"
        )
        self.client.force_login(answered_member(self.user))

    def campaign_url(self, campaign=None):
        campaign = campaign or self.campaign
        return reverse("registration_campaign", kwargs={"campaign_slug": campaign.slug})

    def give_profile(self, confirmed_days_ago=1, **overrides):
        values = {**COMPLETE_PROFILE, **overrides}
        confirmed_at = (
            None
            if confirmed_days_ago is None
            else timezone.now() - timedelta(days=confirmed_days_ago)
        )
        return LearnerProfile.objects.update_or_create(
            user=self.user, defaults={**values, "profile_confirmed_at": confirmed_at}
        )[0]


class InlineProfileTests(LearnerProfileGateTestBase):
    """Owner decision 2026-12-06: registration asks only what is missing.

    A missing profile field is asked inline on the registration card, and a
    profile due for review shows "Is this still correct?" there; the profile
    form and the review page are no longer a detour in front of registering.
    """

    def test_no_profile_asks_the_fields_inline_then_writes_them_back(self):
        response = self.client.get(self.campaign_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "A few details we don")
        for name in ("name", "country", "role"):
            self.assertContains(response, f'name="{name}"')

        self.client.post(
            self.campaign_url(),
            {
                "name": "Ada Learner",
                "country": "Germany",
                "role": CourseRegistration.Role.DATA_ENGINEER,
                "accepted_newsletter": "on",
            },
        )
        registration = CourseRegistration.objects.get()
        self.assertEqual(registration.name, "Ada Learner")
        profile = LearnerProfile.objects.get(user=self.user)
        self.assertEqual(profile.certificate_name, "Ada Learner")
        self.assertEqual(profile.region, "Europe")
        self.assertIsNotNone(profile.profile_confirmed_at)

    def test_a_profile_missing_a_required_field_asks_only_that_one(self):
        self.give_profile(country="")

        response = self.client.get(self.campaign_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-registration-field="country"')
        self.assertContains(response, "Is this still correct?")
        self.assertContains(response, "Ada Learner")

    def test_the_inline_fields_are_required(self):
        self.client.post(self.campaign_url(), {"accepted_newsletter": "on", "name": "A"})

        self.assertFalse(CourseRegistration.objects.exists())

    def test_a_stale_profile_gets_the_quick_confirmation(self):
        self.give_profile(confirmed_days_ago=200)

        response = self.client.get(self.campaign_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Is this still correct?")
        self.assertContains(response, "Ada Learner")
        self.assertContains(response, "Yes, register me")
        self.assertNotContains(response, "A few details we don")

    def test_a_never_confirmed_profile_gets_the_quick_confirmation(self):
        self.give_profile(confirmed_days_ago=None)

        self.assertContains(self.client.get(self.campaign_url()), "Is this still correct?")

    def test_confirming_stamps_the_profile(self):
        profile = self.give_profile(confirmed_days_ago=200)
        before = timezone.now()

        self.client.post(
            self.campaign_url(),
            {
                "name": "Ada Learner",
                "country": "Germany",
                "role": CourseRegistration.Role.DATA_ENGINEER,
                "accepted_newsletter": "on",
            },
        )

        profile.refresh_from_db()
        self.assertGreaterEqual(profile.profile_confirmed_at, before)
        self.assertEqual(CourseRegistration.objects.count(), 1)

    def test_the_review_page_still_records_the_date(self):
        profile = self.give_profile(confirmed_days_ago=200)
        before = timezone.now()

        response = self.client.post(
            reverse("account_profile_review"), {"next": self.campaign_url()}
        )

        self.assertRedirects(response, self.campaign_url(), fetch_redirect_response=False)
        profile.refresh_from_db()
        self.assertGreaterEqual(profile.profile_confirmed_at, before)

    def test_update_on_the_review_step_is_the_profile_form_with_next(self):
        self.give_profile(confirmed_days_ago=200)
        review = self.client.get(reverse("account_profile_review"), {"next": self.campaign_url()})

        update_url = review.context["update_url"]
        self.assertEqual(urlsplit(update_url).path, reverse("account_welcome"))
        self.assertEqual(_query(update_url), {"next": self.campaign_url()})

    def test_a_fresh_profile_registers_in_one_click(self):
        self.give_profile(confirmed_days_ago=10)

        response = self.client.get(self.campaign_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Registering as")
        self.assertNotContains(response, "Is this still correct?")
        self.assertNotContains(response, 'name="country"')

    def test_an_existing_registration_shows_the_registered_state(self):
        CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.cohort,
            user=self.user,
            email=self.user.email,
            name="Ada",
            accepted_newsletter=True,
            email_confirmed=True,
        )

        response = self.client.get(self.campaign_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-registration-state="done"')


class ConfirmationBoundaryTests(LearnerProfileGateTestBase):
    def set_profile_confirmed_at(self, confirmed_at):
        """Complete the member's existing profile, confirmed at an exact instant.

        ``answered_member`` already gave the member a profile row in ``setUp``,
        so the boundary is written onto that row rather than a second one, and
        the member is reloaded so the gate reads the row, not a cached relation.
        """

        LearnerProfile.objects.update_or_create(
            user=self.user, defaults={**COMPLETE_PROFILE, "profile_confirmed_at": confirmed_at}
        )
        self.user = User.objects.get(pk=self.user.pk)

    def test_exactly_180_days_is_still_current(self):
        now = timezone.now()
        self.set_profile_confirmed_at(now - timedelta(days=180))

        self.assertEqual(profile_gate_state(self.user, now=now), GATE_OK)

    def test_one_second_past_180_days_is_stale(self):
        now = timezone.now()
        self.set_profile_confirmed_at(now - timedelta(days=180, seconds=1))

        self.assertEqual(profile_gate_state(self.user, now=now), GATE_STALE)

    @override_settings(LEARNER_PROFILE_CONFIRMATION_MAX_AGE_DAYS=30)
    def test_the_max_age_is_a_setting(self):
        now = timezone.now()
        self.set_profile_confirmed_at(now - timedelta(days=31))

        self.assertEqual(profile_gate_state(self.user, now=now), GATE_STALE)

    def test_no_profile_is_missing(self):
        self.assertEqual(profile_gate_state(self.user), GATE_MISSING)


class NextUrlSafetyTests(LearnerProfileGateTestBase):
    def test_the_profile_form_never_redirects_off_site(self):
        for hostile in ("https://evil.example/", "//evil.example/x", "javascript:alert(1)"):
            with self.subTest(hostile=hostile):
                response = self.client.post(
                    reverse("account_welcome"),
                    {
                        "next": hostile,
                        **{k: v for k, v in COMPLETE_PROFILE.items() if k != "region"},
                    },
                )
                self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)

    def test_the_review_step_never_redirects_off_site(self):
        self.give_profile(confirmed_days_ago=200)
        for hostile in ("https://evil.example/", "//evil.example/x"):
            with self.subTest(hostile=hostile):
                response = self.client.post(reverse("account_profile_review"), {"next": hostile})
                self.assertRedirects(response, "/", fetch_redirect_response=False)

    def test_a_hostile_next_is_not_echoed_into_the_form(self):
        response = self.client.get(reverse("account_welcome"), {"next": "https://evil.example/"})

        self.assertNotContains(response, "evil.example")


class EnrollmentGateTests(LearnerProfileGateTestBase):
    def enrollment_url(self):
        return reverse(
            "cohort_enrollment",
            kwargs={
                "course_slug": self.cohort.course.slug,
                "cohort_identifier": self.cohort.identifier,
            },
        )

    def test_enrolling_without_a_profile_goes_to_the_profile_form(self):
        response = self.client.get(self.enrollment_url())

        self.assertEqual(urlsplit(response["Location"]).path, reverse("account_welcome"))
        self.assertEqual(_query(response["Location"]), {"next": self.enrollment_url()})

    def test_enrolling_with_a_fresh_profile_shows_the_enrollment_form(self):
        self.give_profile()

        self.assertEqual(self.client.get(self.enrollment_url()).status_code, 200)


class PostSignupOnboardingTests(TestCase):
    def _request(self, path="/accounts/signup/"):
        request = RequestFactory().get(path)
        SessionMiddleware(HttpResponse).process_request(request)
        MessageMiddleware(HttpResponse).process_request(request)
        request.session.save()
        return request

    def test_a_new_account_lands_on_the_profile_step_with_next(self):
        user = User.objects.create_user(username="new-one", email="new@example.com")
        request = self._request()
        request.user = user

        response = AccountAdapter(request).post_login(
            request,
            user,
            email_verification="none",
            signal_kwargs=None,
            email=None,
            signup=True,
            redirect_url="/courses/register/gate-zoomcamp",
        )

        self.assertEqual(urlsplit(response["Location"]).path, reverse("account_welcome"))
        self.assertEqual(
            _query(response["Location"]),
            {"next": "/courses/register/gate-zoomcamp", "onboarding": "1"},
        )

    def test_a_new_account_with_nothing_waiting_lands_on_welcome_after_the_profile_step(self):
        user = User.objects.create_user(username="new-two", email="new-two@example.com")
        request = self._request()
        request.user = user

        response = AccountAdapter(request).post_login(
            request,
            user,
            email_verification="none",
            signal_kwargs=None,
            email=None,
            signup=True,
            redirect_url=None,
        )

        self.assertEqual(urlsplit(response["Location"]).path, reverse("account_welcome"))
        self.assertEqual(
            _query(response["Location"]),
            {"next": reverse("welcome"), "onboarding": "1"},
        )

    def test_an_ordinary_sign_in_is_not_redirected(self):
        user = User.objects.create_user(username="old-one", email="old@example.com")
        request = self._request()
        request.user = user

        response = AccountAdapter(request).post_login(
            request,
            user,
            email_verification="none",
            signal_kwargs=None,
            email=None,
            signup=False,
            redirect_url="/courses/",
        )

        self.assertEqual(response["Location"], "/courses/")

    def test_the_onboarding_step_has_no_skip_link(self):
        user = User.objects.create_user(username="skip-one", email="skip@example.com")
        self.client.force_login(answered_member(user))

        page = self.client.get(reverse("account_welcome"), {"next": "/events/", "onboarding": "1"})

        self.assertNotContains(page, "Skip for now")
        self.assertNotIn("skip_url", page.context)


class VerifiedEmailRegistrationTests(LearnerProfileGateTestBase):
    def test_a_verified_account_email_still_requires_registration_confirmation(self):
        self.give_profile()
        EmailAddress.objects.update_or_create(
            user=self.user, email=self.user.email, defaults={"verified": True, "primary": True}
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.campaign_url(), {"accepted_newsletter": "on"}, follow=True
            )

        registration = CourseRegistration.objects.get()
        self.assertFalse(registration.email_confirmed)
        self.assertTrue(registration.email_confirmation_token)
        self.assertEqual(
            list(EmailDelivery.objects.values_list("template_key", flat=True)),
            ["course-registration-confirmation"],
        )
        self.assertContains(response, "Check your inbox to finish registering")
        self.assertNotContains(response, "One last step: verify your email")

        confirm = self.client.get(
            reverse("registration_confirm", args=[registration.email_confirmation_token])
        )
        self.assertEqual(confirm.status_code, 200)
        registration.refresh_from_db()
        self.assertTrue(registration.email_confirmed)

    def test_an_unverified_account_email_keeps_the_double_opt_in(self):
        self.give_profile()

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.campaign_url(), {"accepted_newsletter": "on"}, follow=True
            )

        registration = CourseRegistration.objects.get()
        self.assertFalse(registration.email_confirmed)
        self.assertTrue(registration.email_confirmation_token)
        self.assertTrue(
            EmailDelivery.objects.filter(template_key="course-registration-confirmation").exists()
        )
        self.assertContains(response, "Check your inbox to finish registering")


class RegistrationQuestionTests(LearnerProfileGateTestBase):
    def test_a_course_with_no_questions_skips_the_questions_block(self):
        self.give_profile()

        response = self.client.get(self.campaign_url())

        self.assertNotContains(response, "data-registration-questions")
        self.assertNotContains(response, 'name="experience"')
        self.assertNotContains(response, 'name="company_name"')

    def test_the_profile_is_copied_onto_the_registration(self):
        self.give_profile(years_experience="1_3", linkedin_url="https://linkedin.com/in/ada")
        EmailAddress.objects.update_or_create(
            user=self.user, email=self.user.email, defaults={"verified": True, "primary": True}
        )

        self.client.post(self.campaign_url(), {"accepted_newsletter": "on"})

        registration = CourseRegistration.objects.get()
        self.assertEqual(registration.name, "Ada Learner")
        self.assertEqual(registration.country, "Germany")
        self.assertEqual(registration.region, "Europe")
        self.assertEqual(registration.role, CourseRegistration.Role.DATA_ENGINEER)
        self.assertEqual(registration.company_name, "Acme Data")
        self.assertEqual(registration.years_experience, "1_3")
        self.assertEqual(registration.linkedin_url, "https://linkedin.com/in/ada")

    def test_configured_questions_are_asked_and_stored(self):
        self.campaign.registration_questions = ["comment"]
        self.campaign.save()
        self.give_profile()

        page = self.client.get(self.campaign_url())
        self.assertContains(page, "data-registration-questions")
        self.assertContains(page, 'name="comment"')
        self.assertNotContains(page, 'name="experience"')

        self.client.post(
            self.campaign_url(), {"accepted_newsletter": "on", "comment": "See you there"}
        )
        self.assertEqual(CourseRegistration.objects.get().comment, "See you there")

    def test_mediagen_asks_its_application_and_lands_in_pending_review(self):
        cohort = Cohort.objects.create(
            slug="production-ai-agents-generative-media-2026",
            title="Production AI Agents for Generative Media",
            description="x",
        )
        mediagen = RegistrationCampaign.objects.create(
            slug=GENMEDIA_SLUG,
            title="Production AI",
            current_course=cohort,
            requires_approval=True,
        )
        self.give_profile()
        EmailAddress.objects.update_or_create(
            user=self.user, email=self.user.email, defaults={"verified": True, "primary": True}
        )

        page = self.client.get(self.campaign_url(mediagen))
        self.assertContains(page, "data-registration-questions")
        for name in ("experience", "motivation", "prereq_python", "accepted_nebius_sharing"):
            self.assertContains(page, f'name="{name}"')

        missing = self.client.post(self.campaign_url(mediagen), {"accepted_newsletter": "on"})
        self.assertEqual(missing.status_code, 302)
        self.assertFalse(CourseRegistration.objects.exists())

        response = self.client.post(
            self.campaign_url(mediagen),
            {
                "accepted_newsletter": "on",
                "accepted_nebius_sharing": "on",
                "experience": "5 years of backend work",
                "motivation": "Ship media agents",
                "prereq_python": "on",
            },
            follow=True,
        )

        registration = CourseRegistration.objects.get()
        self.assertEqual(registration.status, CourseRegistration.Status.PENDING)
        self.assertEqual(registration.experience, "5 years of backend work")
        self.assertTrue(registration.prereq_python)
        self.assertEqual(registration.company_name, "Acme Data")
        self.assertFalse(registration.email_confirmed)
        self.assertContains(response, "Check your inbox to finish registering")

        self.client.get(
            reverse("registration_confirm", args=[registration.email_confirmation_token])
        )
        confirmed_page = self.client.get(self.campaign_url(mediagen))
        self.assertContains(confirmed_page, "Application received")
