"""Tests for noindex meta tag on thin pages."""

import logging
from django.test import TestCase, Client
from django.utils import timezone
from datetime import timedelta

from courses.models import (
    Cohort,
    Homework,
    Project,
    ProjectState,
    User,
    Enrollment,
    ProjectSubmission,
)

logger = logging.getLogger(__name__)


class NoIndexMetaTagTestCase(TestCase):
    """Test that noindex meta tag is present on thin pages."""

    def create_course(self):
        return Cohort.objects.create(
            slug="test-course",
            title="Test Course",
            description="Test course description",
        )

    def create_homework(self):
        return Homework.objects.create(
            course=self.course,
            slug="test-homework",
            title="Test Homework",
            due_date=timezone.now() - timedelta(days=1),
            state="SC",
        )

    def create_project(self):
        return Project.objects.create(
            course=self.course,
            slug="test-project",
            title="Test Project",
            submission_due_date=timezone.now() + timedelta(days=7),
            peer_review_due_date=timezone.now() + timedelta(days=14),
            state=ProjectState.COMPLETED.value,
        )

    def create_user_and_enrollment(self):
        self.credentials = {
            "username": "test@test.com",
            "email": "test@test.com",
            "password": "testpass123",
        }
        self.user = User.objects.create_user(**self.credentials)
        return Enrollment.objects.create(
            student=self.user,
            course=self.course,
            display_name="Test User",
        )

    def create_project_submission(self):
        return ProjectSubmission.objects.create(
            project=self.project,
            student=self.user,
            enrollment=self.enrollment,
            github_link="https://github.com/test/test",
            commit_id="abc123",
        )

    def setUp(self):
        """Set up test fixtures."""
        self.client = Client()
        self.course = self.create_course()
        self.homework = self.create_homework()
        self.project = self.create_project()
        self.enrollment = self.create_user_and_enrollment()
        self.project_submission = self.create_project_submission()

    def test_leaderboard_score_breakdown_has_noindex(self):
        """Test that leaderboard score breakdown page has noindex meta tag."""
        url = (
            f"/courses/{self.course.course.slug}/{self.course.year}/"
            f"leaderboard/{self.enrollment.id}/"
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<meta name="robots" content="noindex">')

    def test_project_list_has_noindex(self):
        """Test that project list page has noindex meta tag."""
        url = (
            f"/courses/{self.course.course.slug}/{self.course.year}/"
            f"project/{self.project.slug}/list"
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<meta name="robots" content="noindex">')

    def test_project_eval_has_noindex(self):
        """Test that project evaluation page has noindex meta tag."""
        self.project.state = ProjectState.PEER_REVIEWING.value
        self.project.save()

        self.client.login(
            username=self.credentials["username"], password=self.credentials["password"]
        )
        url = (
            f"/courses/{self.course.course.slug}/{self.course.year}/"
            f"project/{self.project.slug}/eval"
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<meta name="robots" content="noindex">')

    def test_project_results_has_noindex(self):
        """Test that project results page has noindex meta tag."""
        self.client.login(
            username=self.credentials["username"], password=self.credentials["password"]
        )
        url = (
            f"/courses/{self.course.course.slug}/{self.course.year}/"
            f"project/{self.project.slug}/results"
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<meta name="robots" content="noindex">')

    def test_project_stats_has_noindex(self):
        """Test that project statistics page has noindex meta tag."""
        url = (
            f"/courses/{self.course.course.slug}/{self.course.year}/"
            f"project/{self.project.slug}/stats"
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<meta name="robots" content="noindex">')
        # Crawl 2026-12-09: the stats pages carried no canonical; it is the page itself.
        self.assertContains(response, f'<link rel="canonical" href="https://datatalks.club{url}">')

    def test_projects_list_all_has_noindex(self):
        """A cohort's gallery is a filtered state of the course gallery: noindex.

        `_docs/specs/02-url-link-seo-compatibility.md`: the site and course
        galleries are indexable; every filtered state is not.  The cohort
        gallery path is gone (dc1e2e6c: 404, no redirect); its projects are
        the course gallery filtered by year, and the old flat query URL is the
        site gallery's own GET-filtered state, never a redirect.
        """
        family = self.course.course.slug
        cohort_path = f"/courses/{family}/{self.course.identifier}/projects"
        self.assertEqual(self.client.get(cohort_path).status_code, 404)
        for url in (
            f"/courses/{family}/projects?year={self.course.identifier}",
            f"/courses/projects?course={family}&cohort={self.course.identifier}",
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, '<meta name="robots" content="noindex">')

    def test_enrollment_has_noindex(self):
        """Test that enrollment/profile editing page has noindex meta tag."""
        # Must be logged in to access enrollment page
        self.client.login(
            username=self.credentials["username"], password=self.credentials["password"]
        )
        url = f"/courses/{self.course.course.slug}/{self.course.year}/enrollment"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<meta name="robots" content="noindex">')

    def test_homework_stats_has_noindex(self):
        """Test that homework statistics page has noindex meta tag."""
        url = (
            f"/courses/{self.course.course.slug}/{self.course.year}/"
            f"homework/{self.homework.slug}/stats"
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<meta name="robots" content="noindex">')
        # Crawl 2026-12-09: the stats pages carried no canonical; it is the page itself.
        self.assertContains(response, f'<link rel="canonical" href="https://datatalks.club{url}">')

    def test_course_page_does_not_have_noindex(self):
        """Test that main course page does NOT have noindex meta tag."""
        url = f"/courses/{self.course.course.slug}/{self.course.year}"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, '<meta name="robots" content="noindex">')

    def test_course_list_does_not_have_noindex(self):
        """Test that course list page does NOT have noindex meta tag."""
        url = "/"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, '<meta name="robots" content="noindex">')
