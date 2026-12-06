"""An upcoming cohort's registration page reads as registration, not "already open"."""

from __future__ import annotations

from datetime import timedelta

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from courses.models import Cohort, RegistrationCampaign


# The standalone campaign page carries this copy; the course-page section has
# its own state line (courses.views.registration_panel).
@override_settings(REGISTRATION_ON_COURSE_PAGE=False)
class UpcomingCohortRegistrationCopyTests(TestCase):
    def setUp(self) -> None:
        self.cohort = Cohort.objects.create(
            slug="synthetic-zoomcamp-2027",
            title="Synthetic 2027",
            description="Upcoming.",
            start_date=timezone.localdate() + timedelta(days=40),
            github_repo_url="https://github.com/example/synthetic-zoomcamp",
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="synthetic-zoomcamp",
            title="Synthetic Zoomcamp",
            edition_label="2027 cohort",
            current_course=self.cohort,
        )
        from courses.models import Homework, HomeworkState

        Homework.objects.create(
            course=self.cohort,
            slug="intro",
            title="Intro",
            description="",
            due_date=timezone.now() + timedelta(days=50),
            state=HomeworkState.OPEN.value,
        )

    def test_an_upcoming_cohort_reads_as_registration_with_its_start_date(self) -> None:
        response = self.client.get(
            reverse("registration_campaign", kwargs={"campaign_slug": self.campaign.slug})
        )

        self.assertNotContains(response, "The course is already open.")
        start = self.cohort.start_date
        assert start is not None
        self.assertContains(
            response, f"Registration is open. Starts {start:%b} {start.day}, {start.year}."
        )
        self.assertContains(response, "Start the materials now")
        self.assertContains(response, "https://github.com/example/synthetic-zoomcamp")
        self.assertNotContains(response, ">Start course<")

    def test_a_running_cohort_still_reads_as_open(self) -> None:
        Cohort.objects.filter(pk=self.cohort.pk).update(
            start_date=timezone.localdate() - timedelta(days=3)
        )

        response = self.client.get(
            reverse("registration_campaign", kwargs={"campaign_slug": self.campaign.slug})
        )

        self.assertContains(response, "The course is already open.")
        self.assertNotContains(response, "Start the materials now")
