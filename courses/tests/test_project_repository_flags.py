"""The flag_invalid_project_repositories command (CMP 031b292/db90301)."""

from io import StringIO

from django.core.management import call_command

from courses.models import ProjectSubmission
from courses.tests.project_view_base import ProjectViewTestBase


class FlagInvalidProjectRepositoriesTestCase(ProjectViewTestBase):
    def create_submissions(self):
        invalid = ProjectSubmission.objects.create(
            project=self.project,
            student=self.user,
            enrollment=self.enrollment,
            github_link="https://pantry-prod.onrender.com",
            commit_id="abcdef1",
        )
        valid = ProjectSubmission.objects.create(
            project=self.project,
            student=self.user,
            enrollment=self.enrollment,
            github_link="https://github.com/example/project",
            commit_id="abcdef2",
            volunteer_review_only=True,
            invalid_repository_flagged=True,
        )
        return invalid, valid

    def test_flags_invalid_links_and_clears_stale_flags_without_deleting(self):
        invalid, valid = self.create_submissions()
        count_before = ProjectSubmission.objects.count()
        out = StringIO()

        call_command("flag_invalid_project_repositories", stdout=out)

        invalid.refresh_from_db()
        valid.refresh_from_db()
        self.assertTrue(invalid.invalid_repository_flagged)
        self.assertFalse(valid.invalid_repository_flagged)
        self.assertEqual(ProjectSubmission.objects.count(), count_before)
        self.assertIn("Flagged 1 submission(s)", out.getvalue())

    def test_dry_run_changes_nothing(self):
        invalid, valid = self.create_submissions()
        out = StringIO()

        call_command("flag_invalid_project_repositories", "--dry-run", stdout=out)

        invalid.refresh_from_db()
        valid.refresh_from_db()
        self.assertFalse(invalid.invalid_repository_flagged)
        self.assertTrue(valid.invalid_repository_flagged)
        self.assertIn("Would flag 1 submission(s)", out.getvalue())
