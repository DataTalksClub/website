from datetime import timedelta
from unittest.mock import patch

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from courses.models import (
    Cohort,
    Enrollment,
    Project,
    ProjectState,
    ProjectStatistics,
    ProjectSubmission,
    User,
)


def patch_anonymous_statistics():
    """These requests are anonymous: their statistics come from the read-only
    reader behind the shared cache, never ``calculate_project_statistics``
    (intake 14588913)."""

    return patch("courses.views.project_statistics.stored_or_preview_project_statistics")


credentials = dict(
    username="test@test.com",
    email="test@test.com",
    password="12345",
)


class ProjectStatisticsViewTestCase(TestCase):
    def create_admin_user(self):
        return User.objects.create_user(
            username="admin@test.com",
            email="admin@test.com",
            password="admin123",
            is_staff=True,
            is_superuser=True,
        )

    def create_course(self):
        return Cohort.objects.create(
            slug="test-course",
            title="Test Course",
            project_passing_score=10,
        )

    def create_completed_project(self):
        return Project.objects.create(
            course=self.course,
            slug="test-project",
            title="Test Project",
            description="Test project description",
            submission_due_date=timezone.now() + timedelta(days=1),
            peer_review_due_date=timezone.now() + timedelta(days=2),
            state=ProjectState.COMPLETED.value,
        )

    def create_incomplete_project(self):
        return Project.objects.create(
            course=self.course,
            slug="incomplete-project",
            title="Incomplete Project",
            description="Test",
            submission_due_date=timezone.now() + timedelta(days=1),
            peer_review_due_date=timezone.now() + timedelta(days=2),
            state=ProjectState.COLLECTING_SUBMISSIONS.value,
        )

    def setUp(self):
        self.client = Client()
        self.admin_user = self.create_admin_user()
        self.user = User.objects.create_user(**credentials)
        self.course = self.create_course()
        self.project = self.create_completed_project()
        self.incomplete_project = self.create_incomplete_project()

    def create_project_statistics_submission(self):
        enrollment = Enrollment.objects.create(student=self.user, course=self.course)
        return ProjectSubmission.objects.create(
            project=self.project,
            student=self.user,
            enrollment=enrollment,
            github_link="https://github.com/test/repo",
            commit_id="abc123",
            project_score=10,
            total_score=20,
            time_spent=10.0,
        )

    def mock_project_statistics(self, mock_calc):
        mock_stats = ProjectStatistics(
            project=self.project,
            total_submissions=1,
            min_project_score=10,
            max_project_score=10,
            avg_project_score=10.0,
            median_project_score=10.0,
            q1_project_score=10.0,
            q3_project_score=10.0,
            min_total_score=10,
            max_total_score=20,
            avg_total_score=15.0,
            median_total_score=16.0,
            q1_total_score=12.0,
            q3_total_score=18.0,
            min_time_spent=3.0,
            max_time_spent=30.0,
            avg_time_spent=12.5,
            median_time_spent=10.0,
            q1_time_spent=8.0,
            q3_time_spent=15.0,
        )
        mock_calc.return_value = mock_stats
        return mock_stats

    def project_statistics_url(self, project=None):
        return reverse(
            "cohort_project_statistics",
            args=[self.course.course.slug, self.course.identifier, (project or self.project).slug],
        )

    def test_project_statistics_view_success(self):
        """Test successful project statistics view"""
        self.create_project_statistics_submission()

        with patch_anonymous_statistics() as mock_calc:
            self.mock_project_statistics(mock_calc)
            statistics_url = self.project_statistics_url()
            response = self.client.get(statistics_url)

            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Test Project statistics")
            self.assertContains(response, "Project overview")
            self.assertContains(response, "Projects submitted")
            self.assertIn("stats", response.context)
            self.assertIn("stat_sections", response.context)
            self.assertEqual(response.context["project"], self.project)
            self.assertEqual(response.context["course"], self.course)

    def test_project_statistics_view_incomplete_project(self):
        """Test project statistics view redirects for incomplete project"""
        url = self.project_statistics_url(self.incomplete_project)
        response = self.client.get(url, follow=True)

        project_url = reverse(
            "cohort_project",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "project_slug": self.incomplete_project.slug,
            },
        )
        self.assertRedirects(
            response,
            project_url,
        )

        messages = list(response.context["messages"])
        has_incomplete_project_message = False
        for message in messages:
            if "not completed yet" in str(message):
                has_incomplete_project_message = True
                break
        self.assertTrue(has_incomplete_project_message)

    def test_project_statistics_view_nonexistent_project(self):
        """Test project statistics view with non-existent project"""
        url = reverse(
            "cohort_project_statistics",
            args=[
                self.course.course.slug,
                self.course.identifier,
                "nonexistent",
            ],
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, 404)

    def test_project_statistics_view_nonexistent_course(self):
        """Test project statistics view with non-existent course"""
        url = reverse(
            "cohort_project_statistics",
            args=["nonexistent", self.course.identifier, self.project.slug],
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, 404)

    def test_project_statistics_template_rendering(self):
        """Test that the template renders correctly"""
        self.create_project_statistics_submission()

        with patch_anonymous_statistics() as mock_calc:
            self.mock_project_statistics(mock_calc)
            statistics_url = self.project_statistics_url()
            response = self.client.get(statistics_url)

            self.assertEqual(response.status_code, 200)
            self.assertTemplateUsed(response, "projects/stats.html")
            self.assertContains(response, "Test Project statistics")
            self.assertContains(response, "Distribution")
            self.assertContains(response, "middle 50%")
            self.assertContains(response, "Project details")

    def test_project_statistics_render_empty_measures_without_blank_values(self):
        with patch_anonymous_statistics() as mock_calc:
            self.mock_project_statistics(mock_calc)
            response = self.client.get(self.project_statistics_url())

        self.assertContains(
            response,
            "No values were recorded for this measure.",
            count=3,
        )
        self.assertContains(response, "10h")


class ProjectStatisticsSpeedBudgetTests(TestCase):
    """Query and cache-call budgets for the stats page (speed intake).

    The anonymous page reads its cohort and project once (the shell reuses
    the resolved cohort instead of re-reading it) and its statistics in a
    single shared-cache round trip: the page dependency is what the lookup
    read, not a second call.
    """

    def setUp(self):
        self.client = Client()
        self.admin_user = User.objects.create_user(
            username="admin@test.com",
            email="admin@test.com",
            password="admin123",
            is_staff=True,
            is_superuser=True,
        )
        self.user = User.objects.create_user(**credentials)
        self.course = Cohort.objects.create(
            slug="test-course",
            title="Test Course",
            project_passing_score=10,
        )
        self.project = Project.objects.create(
            course=self.course,
            slug="test-project",
            title="Test Project",
            description="Test project description",
            submission_due_date=timezone.now() + timedelta(days=1),
            peer_review_due_date=timezone.now() + timedelta(days=2),
            state=ProjectState.COMPLETED.value,
        )

    def _warm_stats_url(self):
        case = ProjectStatisticsViewTestCase()
        case.client, case.course, case.project, case.user = (
            self.client,
            self.course,
            self.project,
            self.user,
        )
        case.create_project_statistics_submission()
        with patch_anonymous_statistics() as mock_calc:
            case.mock_project_statistics(mock_calc)
            self.assertEqual(self.client.get(case.project_statistics_url()).status_code, 200)
            return case.project_statistics_url()

    def test_warm_anonymous_stats_read_cohort_once_and_cache_once(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from test_support.cache_calls import count_cache_calls

        url = self._warm_stats_url()
        with CaptureQueriesContext(connection) as captured, count_cache_calls() as calls:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        sql = [query["sql"] for query in captured.captured_queries]
        cohort_reads = [s for s in sql if 'WHERE ("courses_course_family"."slug"' in s]
        self.assertEqual(len(cohort_reads), 1, sql)
        stats_reads = [s for s in sql if '"courses_projectstatistics"' in s]
        self.assertEqual(stats_reads, [], sql)
        self.assertEqual(calls.total, 1, calls)
