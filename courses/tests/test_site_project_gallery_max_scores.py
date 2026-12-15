"""Bulk rubric-maximum reads for the site project gallery.

A 25-row gallery page spans many assignments; the page builder used to read
one ``project-max-score`` shared value per assignment -- up to 25 sequential
shared reads on every page-cache miss. It now reads one ``project-max-scores``
map for all of them. These tests pin the single read and the labels it feeds.
"""

from datetime import timedelta
from unittest import mock

from community_base.coursework.models import ReviewCriteriaSet
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from courses.models import Cohort, Course, Enrollment, Project, ProjectSubmission, User
from courses.models.project import (
    ProjectCriteriaAssignment,
    ProjectState,
    ReviewCriteria,
    ReviewCriteriaTypes,
)
from courses.views import site_project_gallery as gallery_view

LOC_MEM_CACHES = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
    "anonymous_pages": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
    "management_rate": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
}


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True, CACHES=LOC_MEM_CACHES)
class GalleryMaxScoresTests(TestCase):
    rubric_project: Project
    yaml_project: Project
    plain_project: Project
    legacy_project: Project

    @classmethod
    def setUpTestData(cls) -> None:
        due = timezone.now() + timedelta(days=7)
        family = Course.objects.create(slug="de-zoomcamp", title="De Zoomcamp")
        cohort_a = Cohort.objects.create(
            course=family,
            slug="de-zoomcamp-2025",
            identifier="2025",
            year=2025,
            title="De Zoomcamp 2025",
            description="",
        )
        cohort_b = Cohort.objects.create(
            course=family,
            slug="de-zoomcamp-2024",
            identifier="2024",
            year=2024,
            title="De Zoomcamp 2024",
            description="",
        )
        cohort_c = Cohort.objects.create(
            course=family,
            slug="de-zoomcamp-2023",
            identifier="2023",
            year=2023,
            title="De Zoomcamp 2023",
            description="",
        )

        def completed_project(cohort: Cohort, slug: str) -> Project:
            return Project.objects.create(
                course=cohort,
                slug=slug,
                title=slug,
                submission_due_date=due,
                peer_review_due_date=due,
                state=ProjectState.COMPLETED.value,
            )

        # An explicitly assigned rubric: 1 + 2 = 3.
        cls.rubric_project = completed_project(cohort_a, "rubric")
        for position, top in enumerate((1, 2)):
            criterion = ReviewCriteria.objects.create(
                course=cohort_a,
                description=f"Criterion {position}",
                options=[
                    {"criteria": "Poor", "score": 0},
                    {"criteria": "Good", "score": top},
                ],
                review_criteria_type=ReviewCriteriaTypes.RADIO_BUTTONS.value,
            )
            ProjectCriteriaAssignment.objects.create(
                project=cls.rubric_project, criteria=criterion, position=position
            )
        # Inline YAML criteria: a scale of 0..5.
        cls.yaml_project = completed_project(cohort_a, "yaml")
        cls.yaml_project.evaluation_criteria = [
            {
                "id": "code",
                "title": "Code quality",
                "type": "scale",
                "options": [
                    {"points": 0, "text": "Poor"},
                    {"points": 5, "text": "Great"},
                ],
            }
        ]
        cls.yaml_project.save(update_fields=["evaluation_criteria"])
        # No rubric at all, in a cohort with no cohort-level criteria either:
        # the label falls back to bare points.
        cls.plain_project = completed_project(cohort_c, "plain")
        # A legacy cohort-level rubric (no explicit assignment): max 4.
        cls.legacy_project = completed_project(cohort_b, "legacy")
        ReviewCriteria.objects.create(
            course=cohort_b,
            description="Legacy criterion",
            options=[
                {"criteria": "Poor", "score": 0},
                {"criteria": "Good", "score": 4},
            ],
            review_criteria_type=ReviewCriteriaTypes.RADIO_BUTTONS.value,
        )

        def scored_submission(
            project: Project, cohort: Cohort, score: int, login: str
        ) -> ProjectSubmission:
            user = User.objects.create_user(username=login, email=f"{login}@example.com")
            enrollment = Enrollment.objects.create(student=user, course=cohort)
            return ProjectSubmission.objects.create(
                project=project,
                student=user,
                enrollment=enrollment,
                github_link=f"https://github.com/example/{login}",
                passed=True,
                project_score=score,
            )

        scored_submission(cls.rubric_project, cohort_a, 2, "max-rubric")
        scored_submission(cls.yaml_project, cohort_a, 4, "max-yaml")
        scored_submission(cls.plain_project, cohort_c, 7, "max-plain")
        scored_submission(cls.legacy_project, cohort_b, 3, "max-legacy")

    def test_bulk_map_matches_each_assignment_rubric(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as captured:
            scored = gallery_view.assignment_max_scores()
        self.assertEqual(
            scored,
            {
                self.rubric_project.pk: 3,
                self.yaml_project.pk: 5,
                self.plain_project.pk: None,
                self.legacy_project.pk: 4,
            },
        )
        # One project read, its prefetches, and one read each for the
        # assigned and legacy rubrics -- however many assignments exist.
        self.assertLessEqual(len(captured), 6, [entry["sql"][:120] for entry in captured])
        with self.assertNumQueries(0):
            self.assertEqual(gallery_view.assignment_max_scores(), scored)

    def test_bulk_scores_prefer_the_reusable_set_without_loading_project_instances(self):
        project = self.yaml_project
        project.criteria_set = ReviewCriteriaSet.objects.create(
            slug="shared-score",
            title="Shared score",
            criteria=[
                *project.evaluation_criteria,
                {**project.evaluation_criteria[0], "id": "docs"},
            ],
        )
        project.save(update_fields=["criteria_set"])

        with self.assertNumQueries(1), mock.patch.object(Project, "from_db") as hydrate:
            scores = gallery_view._build_assignment_max_scores()

        hydrate.assert_not_called()
        self.assertEqual(scores[project.pk], 10)

    def test_page_build_reads_max_scores_once(self):
        from django.core.cache import caches

        caches["anonymous_pages"].clear()
        names: list[str] = []
        real = gallery_view.shared_public_value

        def recording(name, builder, **kwargs):
            names.append(name)
            return real(name, builder, **kwargs)

        bulk_reads: list[bool] = []
        real_bulk = gallery_view.assignment_max_scores

        def recording_bulk(prefetch=True):
            bulk_reads.append(prefetch)
            return real_bulk(prefetch=prefetch)

        with (
            mock.patch.object(gallery_view, "shared_public_value", recording),
            mock.patch.object(gallery_view, "assignment_max_scores", recording_bulk),
        ):
            response = self.client.get(reverse("all_projects"))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("project-max-score", names)
        # One read of the bulk map, through the selection batch (intake
        # f1569b00): never the path's manifest, never once per assignment.
        self.assertEqual(bulk_reads, [False])
        self.assertNotIn("project-max-scores", names)
        self.assertContains(response, "2 / 3")
        self.assertContains(response, "4 / 5")
        self.assertContains(response, "7 pts")
        self.assertContains(response, "3 / 4")

    def test_single_project_max_score_reads_the_bulk_map(self):
        self.assertEqual(gallery_view.project_max_score(self.rubric_project), 3)
        self.assertEqual(gallery_view.project_max_score(self.yaml_project), 5)
        self.assertIsNone(gallery_view.project_max_score(self.plain_project))
