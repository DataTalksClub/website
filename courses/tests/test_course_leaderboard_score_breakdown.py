from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from courses.leaderboard import update_leaderboard
from courses.models import (
    Answer,
    Cohort,
    CohortSharedModule,
    Course,
    Enrollment,
    Homework,
    HomeworkState,
    Project,
    ProjectState,
    ProjectSubmission,
    Question,
    QuestionTypes,
    SharedCurriculum,
    SharedLesson,
    SharedModule,
    Submission,
)
from courses.models.learner_profile import LearnerProfile
from courses.tests.course_leaderboard_base import (
    CourseLeaderboardViewTestBase,
)
from courses.views.course_leaderboard import leaderboard_enrollment


class CourseLeaderboardScoreBreakdownTests(CourseLeaderboardViewTestBase):
    def test_leaderboard_links_to_score_breakdown_without_flag_button(self):
        self.create_leaderboard_enrollment("e1", 100, 1)

        url = self.leaderboard_url()
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "e1")
        self.assertNotContains(response, "Flag this record")

    def test_score_breakdown_has_flag_button(self):
        target = self.create_leaderboard_enrollment("e1", 100, 1)

        url = self.leaderboard_score_breakdown_url(target)
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Flag this record")

    def test_score_breakdown_prompts_owner_to_show_public_profile(self):
        self.client.force_login(self.user)

        url = self.leaderboard_score_breakdown_url()
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Show public profile")
        enrollment_url = reverse(
            "cohort_enrollment",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
            },
        )
        self.assertContains(response, f'href="{enrollment_url}"')

    def test_score_breakdown_does_not_prompt_for_other_record(self):
        target = self.create_leaderboard_enrollment("e1", 100, 1)
        self.client.force_login(self.user)

        url = self.leaderboard_score_breakdown_url(target)
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Show public profile")

    def test_score_breakdown_does_not_prompt_when_profile_public(self):
        self.enrollment.display_public_profile = True
        self.enrollment.save()
        self.client.force_login(self.user)

        url = self.leaderboard_score_breakdown_url()
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Show public profile")

    def test_score_breakdown_shows_score_equations(self):
        self.set_homework_score_breakdown_fixture()
        self.set_project_score_breakdown_fixture()

        url = self.leaderboard_score_breakdown_url()
        response = self.client.get(url)

        self.assert_score_equations(response)
        self.assert_score_breakdown_links(response)


class LeaderboardLessonSqlBudgetTests(TestCase):
    """Query-budget and cache-invalidation tests for Carbon A-12 routes."""

    def setUp(self):
        cache.clear()
        User = get_user_model()
        self.user = User.objects.create_user(
            username="budget_learner",
            email="budget@example.com",
            password="pw",
        )
        self.profile, _ = LearnerProfile.objects.update_or_create(
            user=self.user,
            defaults={
                "about_me": "Original bio",
                "github_url": "https://github.com/original",
            },
        )
        self.course = Course.objects.create(
            slug="budget-course",
            title="Budget Course",
            visible=True,
        )
        self.cohort = Cohort.objects.create(
            course=self.course,
            slug="budget-course-2026",
            identifier="2026",
            year=2026,
            title="Budget Course 2026",
            visible=True,
            curriculum_format="shared",
        )
        self.enrollment = Enrollment.objects.create(
            student=self.user,
            course=self.cohort,
            display_name="Budget Learner",
            display_on_leaderboard=True,
            display_public_profile=True,
            total_score=15,
        )
        self.curriculum = SharedCurriculum.objects.create(course=self.course)
        self.module = SharedModule.objects.create(
            curriculum=self.curriculum,
            slug="01-intro",
            title="Module 1",
            position=1,
            published=True,
        )
        self.lesson1 = SharedLesson.objects.create(
            module=self.module,
            slug="01-start",
            title="Lesson 1",
            position=1,
            published=True,
            rendered_html="<p>Lesson 1 body</p>",
        )
        self.lesson2 = SharedLesson.objects.create(
            module=self.module,
            slug="02-next",
            title="Lesson 2",
            position=2,
            published=True,
            rendered_html="<p>Lesson 2 body</p>",
        )
        self.homework = Homework.objects.create(
            course=self.cohort,
            slug="hw1",
            title="Homework 1",
            due_date=timezone.now() + timedelta(days=7),
            state=HomeworkState.OPEN.value,
        )
        self.scored_homework = Homework.objects.create(
            course=self.cohort,
            slug="hw0",
            title="Scored Homework 0",
            due_date=timezone.now() - timedelta(days=7),
            state=HomeworkState.SCORED.value,
        )
        self.q1 = Question.objects.create(
            homework=self.homework,
            text="Question 1?",
            question_type=QuestionTypes.FREE_FORM.value,
        )
        self.q2 = Question.objects.create(
            homework=self.homework,
            text="Question 2?",
            question_type=QuestionTypes.FREE_FORM.value,
        )
        self.submission = Submission.objects.create(
            homework=self.homework,
            student=self.user,
            enrollment=self.enrollment,
            total_score=5,
        )
        Answer.objects.create(
            submission=self.submission,
            question=self.q1,
            answer_text="Answer 1",
        )
        self.scored_submission = Submission.objects.create(
            homework=self.scored_homework,
            student=self.user,
            enrollment=self.enrollment,
            questions_score=7,
            faq_score=1,
            learning_in_public_score=2,
            total_score=10,
        )
        CohortSharedModule.objects.create(
            cohort=self.cohort,
            shared_module=self.module,
            position=1,
            terminal_homework=self.homework,
        )
        self.project_placed = Project.objects.create(
            course=self.cohort,
            slug="proj1",
            title="Project 1",
            shared_module=self.module,
            submission_due_date=timezone.now() + timedelta(days=14),
            peer_review_due_date=timezone.now() + timedelta(days=21),
            state=ProjectState.COMPLETED.value,
        )
        self.project_unplaced = Project.objects.create(
            course=self.cohort,
            slug="proj2",
            title="Project 2",
            shared_module=None,
            submission_due_date=timezone.now() + timedelta(days=30),
            peer_review_due_date=timezone.now() + timedelta(days=37),
            state=ProjectState.COLLECTING_SUBMISSIONS.value,
        )
        self.project_submission = ProjectSubmission.objects.create(
            project=self.project_placed,
            student=self.user,
            enrollment=self.enrollment,
            passed=True,
            project_score=5,
            total_score=5,
        )
        self.anon_client = Client()
        self.auth_client = Client()
        self.auth_client.force_login(self.user)
        # Warm process-level site_context TTL caches before counting view SQL.
        self.anon_client.get("/courses")

    def _count_table_queries(self, queries, table_name: str) -> int:
        marker = f'FROM "{table_name}"'
        return sum(1 for q in queries if marker in q["sql"])

    def test_leaderboard_enrollment_loads_course_family_in_single_query(self):
        with CaptureQueriesContext(connection) as ctx:
            enrollment = leaderboard_enrollment(
                self.course.slug,
                self.enrollment.id,
                self.cohort.identifier,
            )
            _ = enrollment.course.course.slug
            _ = enrollment.course.course.title
            _ = enrollment.student.username
        self.assertEqual(len(ctx), 1)

    def test_leaderboard_score_breakdown_caches_and_invalidates_on_writes(self):
        url = reverse(
            "cohort_leaderboard_score_breakdown",
            kwargs={
                "course_slug": self.course.slug,
                "cohort_identifier": self.cohort.identifier,
                "enrollment_id": self.enrollment.id,
            },
        )
        cache.clear()
        with CaptureQueriesContext(connection) as cold:
            resp_cold = self.anon_client.get(url)
        self.assertEqual(resp_cold.status_code, 200)
        self.assertContains(resp_cold, "Original bio")
        self.assertContains(resp_cold, "Scored Homework 0")
        self.assertContains(resp_cold, '<meta name="robots" content="noindex">')
        self.assertIn("no-store", resp_cold.headers.get("Cache-Control", ""))
        self.assertIn("private", resp_cold.headers.get("Cache-Control", ""))
        self.assertLessEqual(len(cold), 4)
        self.assertEqual(self._count_table_queries(cold, "courses_course_family"), 0)

        with CaptureQueriesContext(connection) as warm:
            resp_warm = self.anon_client.get(url)
        self.assertEqual(resp_warm.status_code, 200)
        self.assertEqual(len(warm), 1)
        self.assertContains(resp_warm, "Original bio")
        self.assertContains(resp_warm, "Scored Homework 0")

        # Updating a homework submission invalidates the breakdown cache.
        self.scored_submission.questions_score = 9
        self.scored_submission.total_score = 12
        self.scored_submission.save()
        resp_after_hw = self.anon_client.get(url)
        self.assertContains(resp_after_hw, "9 (questions)")

        # Updating a project submission invalidates the breakdown cache.
        self.project_submission.project_score = 8
        self.project_submission.total_score = 8
        self.project_submission.save()
        resp_after_proj = self.anon_client.get(url)
        self.assertContains(resp_after_proj, "8 (project)")

        # Updating LearnerProfile invalidates the breakdown cache.
        self.profile.about_me = "Updated bio"
        self.profile.save()
        resp_after_profile = self.anon_client.get(url)
        self.assertContains(resp_after_profile, "Updated bio")

        # Updating a Homework title invalidates the cohort breakdown cache.
        self.scored_homework.title = "Renamed Scored Homework"
        self.scored_homework.save()
        resp_after_hw_title = self.anon_client.get(url)
        self.assertContains(resp_after_hw_title, "Renamed Scored Homework")

        # Bulk leaderboard refresh also invalidates the breakdown cache.
        Submission.objects.filter(pk=self.scored_submission.pk).update(
            questions_score=11, total_score=14
        )
        update_leaderboard(self.cohort)
        resp_after_bulk = self.anon_client.get(url)
        self.assertContains(resp_after_bulk, "11 (questions)")

    def test_homework_step_query_budget(self):
        url = reverse(
            "cohort_homework_step",
            kwargs={
                "course_slug": self.course.slug,
                "cohort_identifier": self.cohort.identifier,
                "homework_slug": self.homework.slug,
                "homework_step": f"q-{self.q1.pk}",
            },
        )
        # First visit creates the draft row; second visit is steady-state GET.
        first = self.auth_client.get(url)
        self.assertEqual(first.status_code, 200)

        with CaptureQueriesContext(connection) as ctx:
            resp = self.auth_client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertLessEqual(len(ctx), 21)
        # The cohort, homework, questions, module placement, rail modules and
        # the cohort's projects come from the shared cache once warm.
        self.assertEqual(self._count_table_queries(ctx, "courses_homework"), 0)
        self.assertEqual(self._count_table_queries(ctx, "courses_question"), 0)
        self.assertEqual(self._count_table_queries(ctx, "courses_answer"), 1)
        self.assertEqual(self._count_table_queries(ctx, "courses_project"), 0)
        self.assertEqual(self._count_table_queries(ctx, "courses_course_family"), 0)

    def test_shared_module_query_budget(self):
        url = reverse(
            "shared_module",
            kwargs={
                "course_slug": self.course.slug,
                "module_slug": self.module.slug,
            },
        )
        with CaptureQueriesContext(connection) as anon_ctx:
            anon_resp = self.anon_client.get(url)
        self.assertEqual(anon_resp.status_code, 200)
        self.assertLessEqual(len(anon_ctx), 9)
        self.assertEqual(self._count_table_queries(anon_ctx, "courses_course_family"), 0)
        self.assertEqual(self._count_table_queries(anon_ctx, "courses_project"), 1)
        self.assertLessEqual(self._count_table_queries(anon_ctx, "courses_sharedmodule"), 2)

        with CaptureQueriesContext(connection) as auth_ctx:
            auth_resp = self.auth_client.get(url)
        self.assertEqual(auth_resp.status_code, 200)
        self.assertLessEqual(len(auth_ctx), 19)
        self.assertEqual(self._count_table_queries(auth_ctx, "courses_course_family"), 0)
        # Warm from the anonymous visit: the cohort's projects are shared.
        self.assertEqual(self._count_table_queries(auth_ctx, "courses_project"), 0)
        self.assertLessEqual(self._count_table_queries(auth_ctx, "courses_sharedmodule"), 1)

    def test_shared_lesson_query_budget(self):
        url = reverse(
            "shared_lesson",
            kwargs={
                "course_slug": self.course.slug,
                "module_slug": self.module.slug,
                "lesson_slug": self.lesson1.slug,
            },
        )
        with CaptureQueriesContext(connection) as anon_ctx:
            anon_resp = self.anon_client.get(url)
        self.assertEqual(anon_resp.status_code, 200)
        self.assertLessEqual(len(anon_ctx), 6)
        self.assertEqual(self._count_table_queries(anon_ctx, "courses_course_family"), 0)
        self.assertEqual(self._count_table_queries(anon_ctx, "courses_project"), 1)
        self.assertEqual(self._count_table_queries(anon_ctx, "courses_sharedmodule"), 1)

        with CaptureQueriesContext(connection) as auth_ctx:
            auth_resp = self.auth_client.get(url)
        self.assertEqual(auth_resp.status_code, 200)
        self.assertLessEqual(len(auth_ctx), 18)
        self.assertEqual(self._count_table_queries(auth_ctx, "courses_course_family"), 0)
        # Warm from the anonymous visit: the cohort's projects are shared.
        self.assertEqual(self._count_table_queries(auth_ctx, "courses_project"), 0)
        self.assertLessEqual(self._count_table_queries(auth_ctx, "courses_sharedmodule"), 1)
