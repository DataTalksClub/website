from courses.models import (
    ProjectState,
    ProjectSubmission,
)
from courses.models.learner_profile import LearnerProfile
from courses.tests.project_view_base import (
    ProjectViewTestBase,
)


class ProjectViewTestCase(ProjectViewTestBase):
    def test_project_detail_unauthenticated_no_submission(self):
        project_url = self.project_url()
        response = self.client.get(project_url)
        self.assertEqual(response.status_code, 200)

        context = response.context
        submission = context["submission"]

        self.assertIsNone(submission)

        self.assertFalse(context["is_authenticated"])
        self.assertFalse(context["disabled"])
        self.assertTrue(context["accepting_submissions"])

        self.assertEqual(context["project"], self.project)
        self.assertEqual(context["course"], self.course)

    def test_project_detail_displays_optional_instructions_url(self):
        self.project.instructions_url = "https://example.com/project-instructions"
        self.project.save()

        project_url = self.project_url()
        response = self.client.get(project_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Instructions")
        self.assertContains(response, self.project.instructions_url)
        # The design system page draws no icon font: the instructions link is
        # marked as leaving the site by opening in a new context instead.
        self.assertContains(response, 'rel="noopener noreferrer"')

    def test_project_detail_hides_missing_instructions_url(self):
        self.project.instructions_url = ""
        self.project.save()

        project_url = self.project_url()
        response = self.client.get(project_url)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Instructions")

    def test_project_detail_authenticated_certificate_name_is_used(
        self,
    ):
        self.enrollment.display_name = "Display Name"
        self.enrollment.save()
        LearnerProfile.objects.update_or_create(
            user=self.user, defaults={"certificate_name": "Certificate Name"}
        )
        self.user.save()

        response = self.authenticated_project_response()
        self.assertEqual(response.status_code, 200)

        context = response.context
        certificate_name = context["certificate_name"]

        self.assertEqual(certificate_name, "Certificate Name")

    def test_project_detail_authenticated_without_submission(self):
        self.project.learning_in_public_cap_project = 7
        self.project.faq_contribution_field = True
        self.project.save()

        response = self.authenticated_project_response()
        self.assertEqual(response.status_code, 200)

        context = response.context

        submission = context["submission"]
        self.assertIsNone(submission)

        self.assertTrue(context["is_authenticated"])
        self.assertContains(response, "Status: Not saved yet")
        self.assertContains(response, "Save submission")
        self.assertContains(
            response,
            "Add up to 7 public progress links.",
        )
        self.assertContains(
            response,
            'href="/docs/courses/faq/"',
        )
        self.assert_save_submission_copy(response)

    def test_project_detail_explains_which_part_of_commit_id_to_use(self):
        response = self.authenticated_project_response()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Where do I find the commit ID?", count=1)
        self.assertContains(response, "git rev-parse --short HEAD")
        self.assertNotContains(response, "data-cb-form-help")

    def test_project_detail_authenticated_with_submission_copy(self):
        ProjectSubmission.objects.create(
            project=self.project,
            student=self.user,
            enrollment=self.enrollment,
            github_link="https://github.com/test/project",
            commit_id="abc1234",
        )

        response = self.authenticated_project_response()

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["has_submission"])
        self.assertContains(response, ">Submitted<")
        self.assertNotContains(response, "Not submitted")
        self.assertContains(response, "Last saved at:")
        self.assertContains(response, "Update submission")
        self.assert_save_submission_copy(response)

    def test_project_detail_shows_invalid_repository_flag_to_student(
        self,
    ):
        # CMP db90301.
        ProjectSubmission.objects.create(
            project=self.project,
            student=self.user,
            enrollment=self.enrollment,
            github_link="https://github.com/test/project",
            commit_id="abc1234",
            invalid_repository_flagged=True,
        )

        response = self.authenticated_project_response()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Repository link flagged")
        self.assertContains(response, "Your submission remains saved")
        self.assertContains(
            response,
            "wait for course staff to advise you",
        )

    def test_project_detail_when_peer_reviewing(self):
        self.project.state = ProjectState.PEER_REVIEWING.value
        self.project.save()

        response = self.authenticated_project_response()
        self.assertEqual(response.status_code, 200)

        context = response.context

        self.assertEqual(context["project"], self.project)
        self.assertTrue(context["disabled"])

    def test_project_detail_with_scored_project(self):
        self.project.state = ProjectState.COMPLETED.value
        self.project.save()

        response = self.authenticated_project_response()
        self.assertEqual(response.status_code, 200)
        self.assertIn("project", response.context)
        # Check if the context has 'disabled' as True
        self.assertTrue(response.context["disabled"])
        self.assertContains(response, "Submissions closed on", status_code=200)
        self.assertContains(response, "submit this project.", status_code=200)
        self.assertNotContains(
            response,
            "Submission details",
            status_code=200,
        )


class ProjectDetailSpeedBudgetTests(ProjectViewTestBase):
    """Query, cache-call and render budgets for the detail page (speed intake).

    The shell reuses the resolved cohort instead of re-reading it, and the
    Markdown brief renders once per revision into the shared cache instead
    of on every hit.
    """

    def test_anonymous_detail_reads_cohort_once(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.project_url())
        self.assertEqual(response.status_code, 200)
        sql = [query["sql"] for query in captured.captured_queries]
        cohort_reads = [s for s in sql if 'WHERE ("courses_course_family"."slug"' in s]
        self.assertEqual(len(cohort_reads), 1, sql)
        self.assertFalse(any('FROM "courses_registrationcampaign"' in s for s in sql), sql)
        self.assertIn('FROM "courses_course"', cohort_reads[0])

    def test_project_description_renders_once_per_revision(self):
        from unittest import mock

        from courses.views import project_page_context

        with mock.patch.object(
            project_page_context,
            "project_description_html",
            wraps=project_page_context.project_description_html,
        ) as rendered:
            self.assertEqual(self.client.get(self.project_url()).status_code, 200)
            self.assertEqual(self.client.get(self.project_url()).status_code, 200)
        self.assertEqual(rendered.call_count, 1)

    def test_revised_description_renders_again(self):
        self.assertEqual(self.client.get(self.project_url()).status_code, 200)
        self.project.description = "# Changed brief"
        self.project.save()
        response = self.client.get(self.project_url())
        self.assertEqual(response.status_code, 200)
        self.assertIn("Changed brief", response.content.decode())

    def test_authenticated_project_detail_avoids_duplicate_user_profile_and_campaign_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from courses.models import Enrollment, ProjectSubmission

        enrollment, _ = Enrollment.objects.get_or_create(student=self.user, course=self.course)
        ProjectSubmission.objects.create(
            project=self.project,
            student=self.user,
            enrollment=enrollment,
            github_link="https://github.com/student/project-detail-budget",
            commit_id="abc1234",
        )
        self.client.force_login(self.user)
        # Warm shared caches first.
        self.assertEqual(self.client.get(self.project_url()).status_code, 200)

        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.project_url())

        self.assertEqual(response.status_code, 200)
        sql = [query["sql"] for query in captured.captured_queries]
        self.assertFalse(any('"courses_registrationcampaign"' in s for s in sql), sql)
        profile_reads = [s for s in sql if '"courses_learnerprofile"' in s]
        self.assertLessEqual(len(profile_reads), 1, sql)
        enrollment_reads = [
            s
            for s in sql
            if 'FROM "courses_enrollment"' in s and "courses_projectsubmission" not in s
        ]
        self.assertEqual(len(enrollment_reads), 0, sql)
