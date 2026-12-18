"""Closed GenMedia campaign: next-cohort interest, not a live application.

After ``stop_registration`` the campaign keeps ``requires_approval`` as history
but promotes no cohort.  Signed-out visitors must see a plain waitlist (no
application copy, questions or Nebius consent); a registration still attached
to the 2026 cohort and other approval campaigns keep application behaviour.
"""

from django.test import override_settings

from courses.genmedia_policy import CAMPAIGN_SLUG
from courses.models import CourseRegistration
from courses.tests.registration_campaign_base import RegistrationCampaignBase

NEBIUS = "Share my email with Nebius B.V."


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class ClosedGenMediaWaitlistTests(RegistrationCampaignBase):
    def setUp(self):
        super().setUp()
        self.campaign.slug = CAMPAIGN_SLUG
        self.campaign.requires_approval = True
        self.campaign.save(update_fields=["slug", "requires_approval"])

    def close(self):
        self.campaign.current_course = None
        self.campaign.save(update_fields=["current_course"])

    def test_open_application_keeps_application_form(self):
        response = self.client.get(self.campaign_url())
        self.assertContains(response, "Applications are currently open")
        self.assertContains(response, NEBIUS)
        self.assertContains(response, "Send application")

    def test_closed_signed_out_page_is_plain_waitlist(self):
        self.close()
        response = self.client.get(self.campaign_url())
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Applications are currently open")
        self.assertNotContains(response, "Send application")
        self.assertNotContains(response, NEBIUS)
        self.assertNotContains(response, "Nebius")
        self.assertNotContains(response, "Prerequisite")
        self.assertNotContains(response, 'name="experience"')
        self.assertNotContains(response, 'name="motivation"')

    def test_closed_waitlist_needs_no_application_fields(self):
        self.close()
        payload = {"email": "waiter@example.com", "accepted_newsletter": "on"}
        payload.update(name="Wait Er", country="Germany", role=CourseRegistration.Role.ML_ENGINEER)
        from courses.views.registration_form import NewVisitorRegistrationForm

        form = NewVisitorRegistrationForm(payload, campaign=self.campaign)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertNotIn("accepted_nebius_sharing", form.fields)
        self.assertNotIn("experience", form.fields)

        self.campaign.current_course = self.course
        form = NewVisitorRegistrationForm(payload, campaign=self.campaign)
        self.assertFalse(form.is_valid())

    def test_historical_registration_stays_an_application(self):
        from courses.views.registration_panel import _registration_is_application

        registration = CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.course,
            email="old@example.com",
            status=CourseRegistration.Status.PENDING,
        )
        self.close()
        self.assertTrue(_registration_is_application(self.campaign, registration))
        registration.course = None
        self.assertFalse(_registration_is_application(self.campaign, registration))

    def test_privacy_names_only_nebius_email_purpose(self):
        response = self.client.get("/privacy/")
        if response.status_code == 200:
            text = " ".join(response.content.decode().split())
            self.assertIn("share only your email address with Nebius B.V.", text)
            self.assertNotIn("Nothing else from your application", text)
            self.assertNotIn("Sharing your application with a course partner", text)


class ClosedGenMediaCohortCopyTests(RegistrationCampaignBase):
    """The running 2026 cohort keeps its wall but stops inviting applications."""

    def setUp(self):
        super().setUp()
        from courses.models import Course

        family = Course.objects.create(slug=CAMPAIGN_SLUG, title="GenMedia")
        self.course.course = family
        self.course.registration_url = f"https://datatalks.club/register/{CAMPAIGN_SLUG}"
        self.course.requires_registration_approval = True
        self.course.save()
        self.campaign.slug = CAMPAIGN_SLUG
        self.campaign.requires_approval = True
        self.campaign.current_course = None
        self.campaign.save()

    def test_wall_context_flags_closed_applications(self):
        from django.contrib.auth.models import AnonymousUser

        from courses.registration_wall import registration_wall_context

        context = registration_wall_context(self.course, AnonymousUser())
        self.assertTrue(context["registration_applications_closed"])
        self.campaign.current_course = self.course
        self.campaign.save()
        context = registration_wall_context(self.course, AnonymousUser())
        self.assertFalse(context["registration_applications_closed"])

    def test_approval_block_says_closed(self):
        from django.template.loader import render_to_string

        html = render_to_string(
            "courses/_registration_approval.html",
            {"registration_wall_blocked": True, "registration_applications_closed": True},
        )
        self.assertIn("Applications are closed", html)
        self.assertNotIn("Approval required to enroll", html)
        self.assertNotIn("Apply to enroll", html)

    def test_running_state_with_closed_applications_offers_waitlist(self):
        from dataclasses import replace

        from courses.course_state import LIVE_RUNNING, FamilyCourseState

        state = replace(
            FamilyCourseState(LIVE_RUNNING, cohort=self.course, week=5, total_weeks=12),
            applications_closed=True,
        )
        self.assertNotIn("You can still join", state.hero_line)
        self.assertIn("Applications are closed", state.hero_line)
        self.assertEqual(state.primary_label, "Join the next-cohort waitlist")

    def test_cohort_page_renders_waitlist_button(self):
        response = self.client.get(f"/courses/{CAMPAIGN_SLUG}/2026", follow=True)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Applications are closed", html)
        self.assertIn("Join the next-cohort waitlist", html)
        self.assertIn(f"/register/{CAMPAIGN_SLUG}", html)
        self.assertNotIn("Apply for this course", html)
