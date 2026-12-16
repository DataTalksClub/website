"""Projects and review criteria sets declared in a schema-2 cohort.yaml.

Uses the versioned ``llm_zoomcamp_shared`` fixture and adds the two cohort keys
in memory, so the fixture's known-output contract stays untouched.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from community_base.coursework.models import ReviewCriteriaSet
from community_base.coursework.project_results import review_total
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from content_sync.course_repository import CourseRepositoryValidationError, parse_course_repository
from courses.models import (
    Enrollment,
    PeerReview,
    Project,
    ProjectState,
    ProjectSubmission,
    SharedModule,
)
from courses.models.project import PeerReviewState, project_yaml_criteria
from courses.project_assignment import ProjectActionStatus, assign_peer_reviews_for_project
from courses.services.attempt_flow import criteria_url, project_guide_url, submit_url
from courses.services.curriculum_import import import_course_repository_curriculum
from courses.tests.test_shared_curriculum_import import fixture_snapshot, make_command

COHORT = "cohorts/2026/cohort.yaml"
CRITERIA = "cohorts/2026/review_criteria/llm-zoomcamp-project.yaml"
DESCRIPTION = "cohorts/2026/projects/attempt-1.md"

CRITERIA_YAML = b"""slug: llm-zoomcamp-project
title: LLM Zoomcamp project
criteria:
  - id: problem
    title: Problem description
    description: Is the problem described?
    options:
      - {points: 0, text: Not described}
      - {points: 2, text: Clearly described}
"""

PROJECTS_YAML = """review_criteria:
  - cohorts/2026/review_criteria/llm-zoomcamp-project.yaml
projects:
  - slug: project-attempt-1
    title: Project Attempt 1
    module: 01-agentic-rag
    description: cohorts/2026/projects/attempt-1.md
    submission_due: "2026-08-03T23:59:59Z"
    review_due: "2026-08-10T23:59:59Z"
    peers: 3
    criteria_set: llm-zoomcamp-project
"""


def project_snapshot(extra: str = PROJECTS_YAML) -> dict[str, bytes]:
    snapshot = fixture_snapshot()
    snapshot[COHORT] = snapshot[COHORT] + extra.encode()
    snapshot[CRITERIA] = CRITERIA_YAML
    snapshot[DESCRIPTION] = b"# Attempt 1\n\nBuild an end-to-end RAG app.\n"
    return snapshot


def parse_code(snapshot: dict[str, bytes]) -> str:
    with pytest.raises(CourseRepositoryValidationError) as raised:
        parse_course_repository(snapshot)
    return raised.value.diagnostics[0].code


class CohortProjectsParserTests(TestCase):
    def test_parses_criteria_sets_and_projects(self) -> None:
        source = parse_course_repository(project_snapshot())
        cohort = next(c for c in source.cohorts if c.identifier == "2026")
        self.assertEqual([c.slug for c in cohort.criteria_sets], ["llm-zoomcamp-project"])
        self.assertEqual(cohort.criteria_sets[0].criteria[0]["options"][1]["points"], 2)
        project = cohort.projects[0]
        self.assertEqual(project.slug, "project-attempt-1")
        self.assertEqual(project.module, "01-agentic-rag")
        self.assertEqual(project.peers, 3)
        self.assertEqual(project.submission_due, datetime(2026, 8, 3, 23, 59, 59, tzinfo=UTC))
        self.assertIn("end-to-end RAG app", project.description_markdown)

    def test_rejects_unknown_criteria_set_bad_dates_and_outside_paths(self) -> None:
        self.assertEqual(
            parse_code(
                project_snapshot(PROJECTS_YAML.replace("criteria_set: llm", "criteria_set: x"))
            ),
            "project_criteria_set_missing",
        )
        self.assertEqual(
            parse_code(project_snapshot(PROJECTS_YAML.replace("2026-08-10", "2026-08-01"))),
            "project_review_before_submission",
        )
        self.assertEqual(
            parse_code(
                project_snapshot(
                    PROJECTS_YAML.replace("description: cohorts/2026/", "description: ../")
                )
            ),
            "cohort_file_outside_cohort",
        )
        self.assertEqual(
            parse_code(
                project_snapshot(PROJECTS_YAML.replace("module: 01-agentic-rag", "module: 09-x"))
            ),
            "curriculum_source_mismatch",
        )

    def test_rejects_invalid_criteria(self) -> None:
        snapshot = project_snapshot()
        snapshot[CRITERIA] = b"slug: llm-zoomcamp-project\ntitle: X\ncriteria: []\n"
        self.assertEqual(parse_code(snapshot), "review_criteria_invalid")


class CohortProjectsImportTests(TestCase):
    def test_import_upserts_criteria_set_and_project_and_keeps_state_on_reimport(self) -> None:
        import_course_repository_curriculum(make_command(project_snapshot()))

        project = Project.objects.get(course__identifier="2026", slug="project-attempt-1")
        criteria_set = project.course.course.review_criteria_sets.get(
            slug="llm-zoomcamp-project"
        ).criteria_set
        self.assertEqual(project.criteria_set, criteria_set)
        self.assertEqual(project.number_of_peers_to_evaluate, 3)
        self.assertEqual(project.shared_module, SharedModule.objects.get())
        self.assertEqual(project.state, ProjectState.COLLECTING_SUBMISSIONS.value)

        project.state = ProjectState.PEER_REVIEWING.value
        project.save(update_fields=["state"])
        snapshot = project_snapshot(PROJECTS_YAML.replace("peers: 3", "peers: 2"))
        snapshot[CRITERIA] = CRITERIA_YAML.replace(b"Clearly described", b"Well described")
        import_course_repository_curriculum(make_command(snapshot, commit_sha="e" * 40))

        project.refresh_from_db()
        self.assertEqual(project.state, ProjectState.PEER_REVIEWING.value)
        self.assertEqual(project.number_of_peers_to_evaluate, 2)
        criteria_set.refresh_from_db()
        self.assertEqual(criteria_set.criteria[0]["options"][1]["text"], "Well described")

    def test_project_removed_from_source_is_kept(self) -> None:
        import_course_repository_curriculum(make_command(project_snapshot()))
        snapshot = project_snapshot("review_criteria:\n  - " + CRITERIA + "\nprojects: []\n")
        import_course_repository_curriculum(make_command(snapshot, commit_sha="f" * 40))
        self.assertTrue(Project.objects.filter(slug="project-attempt-1").exists())

    def test_import_keeps_recovered_review_window_until_the_authored_deadline_changes(self):
        import_course_repository_curriculum(make_command(project_snapshot()))
        project = Project.objects.get(course__identifier="2026", slug="project-attempt-1")
        original_due = project.peer_review_due_date
        recovered_due = original_due + timedelta(days=8)
        project.review_deadline_rescheduled_from = original_due
        project.peer_review_due_date = recovered_due
        project.save(update_fields=["peer_review_due_date", "review_deadline_rescheduled_from"])

        import_course_repository_curriculum(make_command(project_snapshot(), commit_sha="e" * 40))
        project.refresh_from_db()
        self.assertEqual(project.peer_review_due_date, recovered_due)

        snapshot = project_snapshot(PROJECTS_YAML.replace("2026-08-10", "2026-08-20"))
        import_course_repository_curriculum(make_command(snapshot, commit_sha="f" * 40))
        project.refresh_from_db()
        authored_due = datetime(2026, 8, 20, 23, 59, 59, tzinfo=UTC)
        self.assertEqual(project.peer_review_due_date, authored_due)
        self.assertIsNone(project.review_deadline_rescheduled_from)


class CriteriaPageTests(TestCase):
    def test_criteria_page_lists_the_rubric_and_points_to_the_open_attempt(self) -> None:
        from django.urls import reverse

        import_course_repository_curriculum(make_command(project_snapshot()))
        project = Project.objects.get(slug="project-attempt-1")
        kwargs = {
            "course_slug": project.course.course.slug,
            "cohort_identifier": project.course.identifier,
            "project_slug": project.slug,
        }
        response = self.client.get(reverse("cohort_project_criteria", kwargs=kwargs))
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, '<article class="list-row criteria-row" data-criterion="problem">'
        )
        self.assertContains(response, "up to 2 points")
        self.assertContains(
            response,
            f'href="{reverse("cohort_project", kwargs=kwargs)}">Submit Project Attempt 1</a>',
        )

        page = self.client.get(reverse("cohort_project", kwargs=kwargs))
        self.assertContains(
            page,
            f'href="{reverse("cohort_project_criteria", kwargs=kwargs)}">Evaluation criteria</a>',
        )


class AttemptRailTests(TestCase):
    def test_project_and_review_pages_open_the_attempt_steps_in_the_module_rail(self) -> None:
        from community_base.coursework.peer_pseudonym import peer_pseudonym
        from django.contrib.auth import get_user_model
        from django.urls import reverse

        from courses.models import Enrollment
        from courses.models.project import PeerReview, ProjectSubmission

        import_course_repository_curriculum(make_command(project_snapshot()))
        project = Project.objects.get(slug="project-attempt-1")
        project.state = ProjectState.PEER_REVIEWING.value
        project.save(update_fields=["state"])
        users = [
            get_user_model().objects.create_user(f"rail-{i}", f"rail-{i}@example.test", "pw")
            for i in range(2)
        ]
        submissions = [
            ProjectSubmission.objects.create(
                project=project,
                student=user,
                enrollment=Enrollment.objects.create(student=user, course=project.course),
                github_link=f"https://github.com/example/rail-{i}",
                commit_id="1234567",
            )
            for i, user in enumerate(users)
        ]
        review = PeerReview.objects.create(
            submission_under_evaluation=submissions[1], reviewer=submissions[0]
        )
        kwargs = {
            "course_slug": project.course.course.slug,
            "cohort_identifier": project.course.identifier,
            "project_slug": project.slug,
        }
        self.client.force_login(users[0])
        page = self.client.get(
            reverse("cohort_projects_eval_submit", kwargs={**kwargs, "review_id": review.pk})
        )
        self.assertContains(page, 'data-testid="attempt-rail-steps"')
        peer = peer_pseudonym(users[1].pk, project.course_id)
        self.assertContains(page, 'aria-current="step"')
        self.assertContains(page, f"Review 1: {peer}")
        self.assertContains(page, 'data-attempt-status="review">Review 0/1</span>')

        submit_page = self.client.get(reverse("cohort_project", kwargs=kwargs))
        self.assertContains(submit_page, 'data-step-done="true"')


class MediaGenProjectGuideTests(TestCase):
    early: Project
    first: Project
    second: Project
    user: User

    @classmethod
    def setUpTestData(cls):
        import_course_repository_curriculum(make_command(project_snapshot()))
        cls.first = Project.objects.select_related("course__course").get(slug="project-attempt-1")
        family = cls.first.course.course
        family.slug = "production-ai-agents-generative-media"
        family.save(update_fields=["slug"])
        cls.first.description = (
            "# Production Multimodal Agent\n\n"
            "Build a multimodal agent. Attempt 1 closes on 15 January.\n\n"
            "[Research evaluation criteria](#research-evaluation-criteria)\n\n"
            "## Research evaluation criteria\n\nReport comparison results."
        )
        cls.first.submission_due_date = timezone.now() + timedelta(days=7)
        cls.first.save(update_fields=["description", "submission_due_date"])
        cls.early = Project.objects.create(
            course=cls.first.course,
            slug="capstone0",
            title="Capstone Project, Attempt 0",
            description=cls.first.description,
            criteria_set=cls.first.criteria_set,
            submission_due_date=cls.first.submission_due_date - timedelta(days=3),
            peer_review_due_date=cls.first.submission_due_date + timedelta(days=2),
        )
        cls.second = Project.objects.create(
            course=cls.first.course,
            shared_module=cls.first.shared_module,
            slug="project-attempt-2",
            title="Project Attempt 2",
            description=cls.first.description,
            criteria_set=cls.first.criteria_set,
            submission_due_date=cls.first.submission_due_date + timedelta(days=14),
            peer_review_due_date=cls.first.submission_due_date + timedelta(days=21),
        )
        cls.user = get_user_model().objects.create_user("mediagen-learner")

    def test_guide_and_criteria_have_distinct_content_and_the_same_projects_rail(self):
        guide_url = project_guide_url(self.first)
        criteria = reverse(
            "cohort_project_section_criteria",
            args=[self.first.course.course.slug, self.first.course.identifier],
        )
        guide_page = self.client.get(guide_url)
        criteria_page = self.client.get(criteria)
        self.assertContains(guide_page, "<h2>Production Multimodal Agent</h2>", html=True)
        self.assertContains(guide_page, 'id="research-evaluation-criteria"')
        self.assertNotContains(guide_page, 'data-criterion="problem"')
        self.assertContains(criteria_page, 'data-criterion="problem"')
        self.assertContains(criteria_page, f'href="{guide_url}#research-evaluation-criteria"')
        self.assertNotContains(criteria_page, "Build a multimodal agent.")
        for attempt in (self.early, self.first, self.second):
            with self.subTest(attempt=attempt.slug):
                self.assertContains(guide_page, f'href="{submit_url(attempt)}"')
                self.assertContains(criteria_page, f'href="{submit_url(attempt)}"')
                self.assertRedirects(self.client.get(criteria_url(attempt)), criteria)

    def test_attempt_pages_show_form_and_flat_rail(self):
        self.client.force_login(self.user)
        for attempt in (self.early, self.first, self.second):
            with self.subTest(attempt=attempt.slug):
                response = self.client.get(submit_url(attempt))
                self.assertContains(response, 'data-project-editable="true"')
                self.assertContains(response, f'href="{project_guide_url(attempt)}"')
                self.assertNotContains(response, "Build a multimodal agent.")
                self.assertContains(response, 'data-testid="projects-rail"')
                self.assertNotContains(response, 'aria-label="In this module"')
                content = response.content.decode()
                positions = [
                    content.index(f'data-attempt="{slug}"')
                    for slug in ("capstone0", "project-attempt-1", "project-attempt-2")
                ]
                self.assertEqual(positions, sorted(positions))
                self.assertNotContains(response, 'data-attempt-status="open"')
                self.assertNotContains(response, 'data-testid="attempt-rail-steps"')

    def test_unknown_cohort_guide_returns_not_found(self):
        url = reverse(
            "cohort_project_guide",
            kwargs={"course_slug": "llm-zoomcamp", "cohort_identifier": "2026"},
        )
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_research_attempts_use_their_own_rubric_for_display_and_peer_review(self):
        scales = {
            "question-and-hypothesis": 4,
            "baseline-and-comparison": 4,
            "executed-experiment": 4,
            "measurements": 4,
            "reproducibility-and-conclusions": 4,
            "presentation": 2,
        }
        criteria_set = ReviewCriteriaSet.objects.create(
            slug="mediagen-capstone-research",
            title="Research",
            criteria=[
                {
                    "id": criterion_id,
                    "title": criterion_id.replace("-", " ").capitalize(),
                    "type": "scale",
                    "options": [
                        {"points": points, "text": label}
                        for points, label in (
                            (0, "Missing"),
                            (maximum // 2, "Partial"),
                            (maximum, "Complete"),
                        )
                    ],
                }
                for criterion_id, maximum in scales.items()
            ],
        )
        cohort = self.first.course
        due = timezone.now() - timedelta(hours=2)
        attempts = [
            Project.objects.create(
                course=cohort,
                slug=f"research-attempt-{number}",
                title=f"Research Attempt {number}",
                criteria_set=criteria_set,
                submission_due_date=due + timedelta(days=14 * (number - 1)),
                peer_review_due_date=due + timedelta(days=14 * (number - 1) + 7),
            )
            for number in (1, 2)
        ]
        standard_url = reverse(
            "cohort_project_section_criteria", args=[cohort.course.slug, cohort.identifier]
        )
        standard = self.client.get(standard_url)
        self.assertContains(standard, 'data-criterion="problem"')
        self.assertNotContains(standard, 'data-criterion="question-and-hypothesis"')
        self.assertContains(standard, f'href="{criteria_url(attempts[0])}"')
        self.assertRedirects(self.client.get(criteria_url(self.first)), standard_url)
        for project in attempts:
            response = self.client.get(criteria_url(project))
            self.assertContains(
                response, "<h1>Research Project Evaluation Criteria</h1>", html=True
            )
            self.assertContains(response, 'data-criterion="question-and-hypothesis"')
            self.assertContains(response, "up to 22 points")
            self.assertNotContains(response, 'data-criterion="problem"')

        for index in range(4):
            user = get_user_model().objects.create_user(f"research-reviewer-{index}")
            enrollment = Enrollment.objects.create(student=user, course=cohort)
            for project in (self.first, *attempts):
                ProjectSubmission.objects.create(
                    project=project,
                    student=user,
                    enrollment=enrollment,
                    github_link=f"https://github.com/example/research-{index}",
                    commit_id="a123456",
                )
        research = attempts[0]
        status, _ = assign_peer_reviews_for_project(research, preserve_review_deadline=True)
        self.assertEqual(status, ProjectActionStatus.OK)
        self.assertEqual(PeerReview.objects.filter(reviewer__project=research).count(), 12)
        self.assertEqual(
            PeerReview.objects.exclude(
                reviewer__project=research, submission_under_evaluation__project=research
            ).count(),
            0,
        )
        review = PeerReview.objects.filter(reviewer__project=research).first()
        assert review is not None
        self.client.force_login(review.reviewer.student)
        review_url = reverse(
            "cohort_projects_eval_submit",
            args=[cohort.course.slug, cohort.identifier, research.slug, review.pk],
        )
        form = self.client.get(review_url)
        self.assertContains(form, "(4 points)")
        self.assertNotContains(form, 'name="criterion-problem"')
        response = self.client.post(review_url, {f"criterion-{key}": 2 for key in scales})
        self.assertEqual(response.status_code, 302)
        review.refresh_from_db()
        self.assertEqual(review.state, PeerReviewState.SUBMITTED.value)
        self.assertEqual(review_total(project_yaml_criteria(research), review.criteria_scores), 22)
