from django.test import override_settings

from courses.genmedia_policy import CAMPAIGN_SLUG
from courses.models import (
    CourseRegistration,
    Enrollment,
)
from courses.tests.registration_campaign_base import RegistrationCampaignBase


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=False)
class RegistrationApplicationGateTests(RegistrationCampaignBase):
    """Application-style registration for Mikhail's Production AI course.

    Limited seats, medium-advanced level: name, role and experience are
    required, submissions stay pending for operator review, and nothing
    auto-enrolls the applicant into the cohort.
    """

    def setUp(self):
        super().setUp()
        self.campaign.requires_approval = True
        self.campaign.application_notice = (
            "4 weeks, about 8-10 hours per week. "
            "Prerequisites: Python, Docker basics, HTTP APIs, command line."
        )
        self.campaign.save(update_fields=["requires_approval", "application_notice"])

    def application_payload(self, **overrides):
        payload = {
            "email": "applicant@example.com",
            "name": "Applicant One",
            "country": "Germany",
            "role": CourseRegistration.Role.ML_ENGINEER,
            "experience": "3 years of ML, shipped two LLM services",
            "years_experience": CourseRegistration.YearsExperience.THREE_TO_SIX,
            "prereq_python": "on",
            "prereq_docker": "on",
            "prereq_http_apis": "on",
            "prereq_cli": "on",
            "linkedin_url": "https://www.linkedin.com/in/applicant-one",
            "github_url": "https://github.com/applicant-one",
            "motivation": "I want to run media models on GPUs in production",
            "comment": "Looking forward to it",
            "accepted_newsletter": "on",
            "accepted_nebius_sharing": "on",
        }
        payload.update(overrides)
        return payload

    def test_approval_page_shows_application_disclaimer(self):
        response = self.client.get(self.campaign_url())

        self.assertEqual(response.status_code, 200)
        # Approved copy (t4334u/t4336u), no heading.
        self.assertContains(response, "Applications are currently open for the 2026 cohort.")
        self.assertContains(response, "The course is medium to advanced.")
        self.assertNotContains(response, "Limited seats")
        self.assertNotContains(response, "acceptance is not")

    @staticmethod
    def page_text(response) -> str:
        """The page's HTML with each run of whitespace folded to one space."""

        return " ".join(response.content.decode().split())

    def callout(self) -> str:
        """The application callout's HTML, whitespace folded, as the page rendered it."""

        response = self.client.get(self.campaign_url())
        marker = 'class="callout callout-info registration-application"'
        self.assertIn(marker, response.content.decode())
        return self.page_text(response).split(marker)[1].split("</div>")[0]

    def test_application_callout_names_no_cutoff_date_and_takes_late_joiners(self):
        # Owner, intake f23cd3c7: applications are open now and no cutoff date
        # is published; approved late joiners use the recordings and submit
        # the work that is still open.
        callout = self.callout()

        self.assertIn(
            "Approved late joiners can use the recordings and submit work that is still open.",
            callout,
        )
        # The eligibility criteria are the approved ones, unchanged.
        self.assertIn(
            "We review each one and accept engineers who already know Python, Docker, "
            "HTTP APIs and the command line.",
            callout,
        )
        self.assertNotIn("open until", callout)
        self.assertNotIn("Nov 2026", callout)
        self.assertEqual(callout.count("<p"), 1)

    def test_shared_application_callout_carries_no_course_schedule(self):
        # The callout is shared by every application-review course (intake
        # 64a4d6de): a hard-coded MediaGen timetable went stale (five weeks,
        # a past Q&A, a guessed project date) and leaked into other courses.
        callout = self.callout()

        for stale in (
            "Four modules",
            "five weeks",
            "Q&amp;A",
            "Tue 10 Nov",
            "Mon 16 Nov",
            "capstone",
            "15 Jan",
            "8–10 hours",
        ):
            self.assertNotIn(stale, callout)

    def test_application_callout_names_the_campaigns_own_cohort(self):
        # Never a hard-coded cohort: another edition's campaign says its own.
        self.course.identifier = "2027"
        self.course.save(update_fields=["identifier"])

        response = self.client.get(self.campaign_url())

        self.assertContains(response, "Applications are currently open for the 2027 cohort.")
        self.assertNotContains(response, "for the 2026 cohort.")

    def test_application_callout_falls_back_to_the_campaigns_edition_label(self):
        self.campaign.current_course = None
        self.campaign.save(update_fields=["current_course"])

        response = self.client.get(self.campaign_url())

        self.assertContains(response, "Applications are currently open for the 2026 cohort.")

    def test_application_callout_names_no_cohort_the_campaign_does_not_have(self):
        self.campaign.current_course = None
        self.campaign.edition_label = ""
        self.campaign.save(update_fields=["current_course", "edition_label"])

        response = self.client.get(self.campaign_url())

        self.assertIn(
            "Applications are currently open. We review each one", self.page_text(response)
        )

    def test_an_open_campaign_shows_no_application_callout(self):
        # The callout lives and dies with the application campaign: closing
        # the campaign (a cutoff) takes "applications are currently open" with it.
        self.campaign.requires_approval = False
        self.campaign.application_notice = ""
        self.campaign.save(update_fields=["requires_approval", "application_notice"])

        response = self.client.get(self.campaign_url())

        self.assertNotContains(response, "Applications are currently open")
        self.assertNotContains(response, "Approved late joiners")
        self.assertNotContains(response, "registration-application")

    def test_notice_already_in_the_copy_is_not_printed_twice(self):
        self.campaign.marketing_markdown = (
            "## Learn LLMs\n\n" + self.campaign.application_notice + "\n"
        )
        self.campaign.save(update_fields=["marketing_markdown"])

        response = self.client.get(self.campaign_url())

        self.assertContains(response, "Applications are currently open for the 2026 cohort.")
        self.assertContains(response, "Prerequisites: Python", count=1)

    def test_approval_campaign_requires_role_and_experience(self):
        url = self.campaign_url()
        payload = self.application_payload()
        del payload["role"]
        del payload["experience"]

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(CourseRegistration.objects.count(), 0)
        self.assertContains(response, "This field is required.")

    def test_approval_campaign_nebius_email_sharing_is_optional(self):
        url = self.campaign_url()
        payload = self.application_payload()
        del payload["accepted_nebius_sharing"]

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, payload)

        self.assertNotContains(response, "This field is required.", status_code=response.status_code)
        registration = CourseRegistration.objects.get()
        self.assertFalse(registration.accepted_nebius_sharing)

    def test_approval_page_offers_new_roles_and_years(self):
        response = self.client.get(self.campaign_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Founder/CTO")
        self.assertContains(response, "MLOps/Platform Engineer")
        self.assertContains(
            response,
            "Share my email with Nebius B.V. so it can send me Nebius credits after Homework 2",
        )
        self.assertNotContains(response, "Nebius Academy")
        self.assertNotContains(response, "Required for application-review courses")

    def test_approval_accepts_new_roles_and_optional_years(self):
        url = self.campaign_url()

        for role in (
            CourseRegistration.Role.FOUNDER_CTO,
            CourseRegistration.Role.MLOPS_PLATFORM,
        ):
            payload = self.application_payload(
                email=f"{role}@example.com",
                role=role,
            )
            del payload["years_experience"]
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(url, payload)
            self.assertEqual(response.status_code, 200)
            registration = CourseRegistration.objects.get(email_normalized=f"{role}@example.com")
            self.assertEqual(registration.role, role)
            self.assertEqual(registration.years_experience, "")
            self.assertTrue(registration.accepted_nebius_sharing)

    def test_approval_submission_stays_pending_with_new_fields(self):
        url = self.campaign_url()

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, self.application_payload())

        self.assertEqual(response.status_code, 200)
        registration = CourseRegistration.objects.get()
        self.assertEqual(registration.status, CourseRegistration.Status.PENDING)
        self.assertEqual(registration.experience, "3 years of ML, shipped two LLM services")
        self.assertEqual(
            registration.years_experience,
            CourseRegistration.YearsExperience.THREE_TO_SIX,
        )
        self.assertTrue(registration.accepted_nebius_sharing)
        self.assertTrue(registration.prereq_python)
        self.assertTrue(registration.prereq_docker)
        self.assertTrue(registration.prereq_http_apis)
        self.assertTrue(registration.prereq_cli)
        self.assertEqual(registration.linkedin_url, "https://www.linkedin.com/in/applicant-one")
        self.assertEqual(registration.github_url, "https://github.com/applicant-one")
        self.assertEqual(
            registration.motivation,
            "I want to run media models on GPUs in production",
        )
        self.assertEqual(registration.region, "Europe")
        self.assertFalse(registration.email_confirmed)
        self.assertContains(response, "Check your inbox to finish registering")
        self.assertContains(response, "MUST click the confirmation link")
        self.assertContains(response, "After you confirm your email, we review your application")

    def test_approval_submission_does_not_create_enrollment(self):
        url = self.campaign_url()

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url, self.application_payload())

        registration = CourseRegistration.objects.get()
        self.assertEqual(Enrollment.objects.filter(course=registration.course).count(), 0)

    def test_ukraine_region_is_required_and_persisted_for_genmedia_campaign(self):
        self.campaign.slug = CAMPAIGN_SLUG
        self.campaign.save(update_fields=["slug"])
        payload = self.application_payload(country="Ukraine")

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.campaign_url(), payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(CourseRegistration.objects.count(), 0)
        self.assertContains(response, "Select your region or oblast.")

        payload["ukraine_region"] = "lviv"
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.campaign_url(), payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(CourseRegistration.objects.count(), 1)
        self.assertEqual(CourseRegistration.objects.get().ukraine_region, "lviv")

    def test_region_question_is_only_rendered_for_genmedia_campaign(self):
        response = self.client.get(self.campaign_url())
        self.assertNotContains(response, "Which part of Ukraine do you live in?")

        self.campaign.slug = CAMPAIGN_SLUG
        self.campaign.save(update_fields=["slug"])
        response = self.client.get(self.campaign_url())
        self.assertContains(response, "Which part of Ukraine do you live in?")
        self.assertContains(response, "Donetsk Oblast (DPR-occupied)")

    def test_open_campaign_keeps_experience_optional_and_approves(self):
        self.campaign.requires_approval = False
        self.campaign.application_notice = ""
        self.campaign.save(update_fields=["requires_approval", "application_notice"])

        url = self.campaign_url()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, self.registration_payload())

        self.assertEqual(response.status_code, 200)
        registration = CourseRegistration.objects.get()
        self.assertEqual(registration.status, CourseRegistration.Status.APPROVED)
        self.assertEqual(registration.experience, "")
        self.assertEqual(registration.years_experience, "")
        self.assertFalse(registration.accepted_nebius_sharing)
        self.assertFalse(registration.email_confirmed)
        self.assertContains(response, "Check your inbox to finish registering")
        self.assertNotContains(response, "Limited seats")

    def test_open_campaign_hides_nebius_sharing_consent(self):
        self.campaign.requires_approval = False
        self.campaign.application_notice = ""
        self.campaign.save(update_fields=["requires_approval", "application_notice"])

        response = self.client.get(self.campaign_url())

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Nebius and Nebius Academy")


class ApplicationCampaignOpenCourseBoxTests(RegistrationCampaignBase):
    """CMP 159e8a4: no "start now" box beside "acceptance is not automatic"."""

    def setUp(self):
        super().setUp()
        from datetime import timedelta

        from django.utils import timezone

        from courses.models import Homework

        Homework.objects.create(
            course=self.course,
            title="Homework 1",
            slug="hw1",
            due_date=timezone.now() + timedelta(days=7),
        )

    def context_for(self, registration=None):
        from unittest.mock import patch

        from django.contrib.auth.models import AnonymousUser
        from django.contrib.sessions.backends.db import SessionStore
        from django.test import RequestFactory

        from courses.views import registration as registration_views
        from courses.views.registration_panel import registration_panel_context

        request = RequestFactory().get(self.campaign_url())
        request.user = AnonymousUser()
        request.session = SessionStore()
        # The standalone page reads the reader's registration from the panel;
        # hand it the one under test.
        panel = registration_panel_context(request, self.campaign, page_path=request.path)
        panel["registration"] = registration
        with patch.object(registration_views, "registration_panel_context", return_value=panel):
            return registration_views._standalone_context(request, self.campaign)

    def registration(self, status):
        return CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.course,
            email="applicant@example.com",
            status=status,
        )

    def test_open_course_box_without_an_approval_step(self):
        self.assertTrue(self.context_for()["course_is_open"])

    def test_application_campaign_hides_the_open_course_box(self):
        self.campaign.requires_approval = True
        self.campaign.save(update_fields=["requires_approval"])

        self.assertFalse(self.context_for()["course_is_open"])
        pending = self.registration(CourseRegistration.Status.PENDING)
        self.assertFalse(self.context_for(pending)["course_is_open"])

        response = self.client.get(self.campaign_url())
        self.assertContains(response, "Applications are currently open for the 2026 cohort.")
        self.assertNotContains(response, "The course is already open.")
        self.assertNotContains(response, "You can start now")

    def test_approved_applicant_keeps_start_course(self):
        self.campaign.requires_approval = True
        self.campaign.save(update_fields=["requires_approval"])
        approved = self.registration(CourseRegistration.Status.APPROVED)

        self.assertTrue(self.context_for(approved)["course_is_open"])


class UkraineRegionHelpTextTests(RegistrationCampaignBase):
    def test_ukraine_region_has_no_helper_text(self):
        # CMP c5adb94 dropped the "Required when your country is Ukraine." line.
        from courses.views.registration_form import CourseRegistrationForm

        field = CourseRegistrationForm.base_fields["ukraine_region"]
        self.assertEqual(field.help_text, "")
