from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase
from django.utils import timezone

from courses.models import Cohort, Course, Enrollment, PeerReview, Project, ProjectSubmission
from courses.models.project import CourseReviewCriteriaSet
from courses.services.curriculum_import import (
    CurriculumImportError,
    import_course_repository_curriculum,
)
from courses.services.project_criteria_sets import create_course_review_criteria_set
from courses.tests.test_cohort_projects_import import CRITERIA as SOURCE_CRITERIA
from courses.tests.test_cohort_projects_import import project_snapshot
from courses.tests.test_shared_curriculum_import import make_command

CRITERIA = [
    {
        "id": "outcome",
        "title": "Outcome",
        "type": "scale",
        "options": [{"points": 0, "text": "Missing"}, {"points": 4, "text": "Demonstrated"}],
    }
]


class CourseReviewCriteriaSetTests(TestCase):
    def setUp(self):
        primary = Course.objects.create(slug="examples", title="Examples")
        secondary = Course.objects.create(slug="other", title="Other")
        self.cohort = Cohort.objects.create(
            slug="examples-2027", identifier="2027", year=2027, course=primary
        )
        self.other_cohort = Cohort.objects.create(
            slug="other-2027", identifier="2027", year=2027, course=secondary
        )

    def make_set(self, cohort, slug="research"):
        return create_course_review_criteria_set(
            cohort.course, slug, "Research", "", CRITERIA
        ).criteria_set

    def test_sets_can_be_reused_in_a_course_and_cannot_cross_courses(self):
        criteria_set = self.make_set(self.cohort)
        other_set = self.make_set(self.other_cohort)
        second_cohort = Cohort.objects.create(
            slug="examples-2028", identifier="2028", year=2028, course=self.cohort.course
        )
        self.make_set(self.cohort, slug="standard")

        Project(course=self.cohort, criteria_set=criteria_set).clean()
        Project(course=second_cohort, criteria_set=criteria_set).clean()
        self.assertNotEqual(criteria_set.pk, other_set.pk)
        self.assertEqual(self.cohort.course.review_criteria_sets.count(), 2)
        with self.assertRaisesMessage(ValidationError, "Choose a set that belongs to this course."):
            Project(course=self.cohort, criteria_set=other_set).clean()

    def test_an_explicit_studio_assignment_survives_repository_import(self):
        import_course_repository_curriculum(make_command(project_snapshot()))
        project = Project.objects.get(slug="project-attempt-1")
        chosen = self.make_set(project.course)
        project.criteria_set = chosen
        project.criteria_set_operator_managed = True
        project.save(update_fields=["criteria_set", "criteria_set_operator_managed"])

        import_course_repository_curriculum(make_command(project_snapshot(), commit_sha="e" * 40))

        project.refresh_from_db()
        self.assertEqual(project.criteria_set_id, chosen.pk)
        self.assertTrue(project.criteria_set_operator_managed)

    def test_import_cannot_change_existing_review_score_options(self):
        snapshot = project_snapshot()
        import_course_repository_curriculum(make_command(snapshot))
        project = Project.objects.get(slug="project-attempt-1")
        student = get_user_model().objects.create(email="criteria-fixture@example.com")
        enrollment = Enrollment.objects.create(student=student, course=project.course)
        submission = ProjectSubmission.objects.create(
            project=project, student=student, enrollment=enrollment
        )
        PeerReview.objects.create(submission_under_evaluation=submission, reviewer=submission)

        snapshot[SOURCE_CRITERIA] = snapshot[SOURCE_CRITERIA].replace(b"points: 2", b"points: 4")
        with self.assertRaisesMessage(
            CurriculumImportError, "review_criteria_locked_after_assignment"
        ):
            import_course_repository_curriculum(make_command(snapshot, commit_sha="f" * 40))

        criteria_set = project.criteria_set
        assert criteria_set is not None
        criteria_set.refresh_from_db()
        self.assertEqual(criteria_set.criteria[0]["options"][1]["points"], 2)

    def test_backfill_splits_a_shared_legacy_set_without_changing_review_criteria(self):
        criteria_set = self.make_set(self.cohort)
        CourseReviewCriteriaSet.objects.filter(criteria_set=criteria_set).delete()
        deadline = timezone.now()
        projects = [
            Project.objects.create(
                course=cohort,
                slug="attempt-1",
                title="Attempt 1",
                submission_due_date=deadline,
                peer_review_due_date=deadline + timedelta(days=7),
                criteria_set=criteria_set,
            )
            for cohort in (self.cohort, self.other_cohort)
        ]
        migration = import_module("courses.migrations.0088_course_review_criteria_sets")
        migration.backfill_course_owners(apps, SimpleNamespace(connection=connection))

        for project in projects:
            project.refresh_from_db()
            owned = project.criteria_set
            assert owned is not None
            self.assertEqual(owned.criteria, criteria_set.criteria)
            self.assertEqual(owned.dtc_owner.course_id, project.course.course_id)
        self.assertNotEqual(projects[0].criteria_set_id, projects[1].criteria_set_id)
