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
        self.assertContains(response, "Show my profile on the leaderboard")
        toggle_url = reverse(
            "cohort_leaderboard_toggle_public_profile",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "enrollment_id": self.enrollment.id,
            },
        )
        self.assertContains(response, f'action="{toggle_url}"')
        self.assertContains(response, f'href="{reverse("account_settings")}"')
        self.assertContains(response, "Edit profile")

    def test_score_breakdown_does_not_prompt_for_other_record(self):
        target = self.create_leaderboard_enrollment("e1", 100, 1)
        self.client.force_login(self.user)

        url = self.leaderboard_score_breakdown_url(target)
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Show my profile on the leaderboard")
        self.assertNotContains(response, "Switch back to anonymous")

    def test_score_breakdown_shows_switch_back_button_when_profile_public(self):
        self.enrollment.display_public_profile = True
        self.enrollment.save()
        self.client.force_login(self.user)

        url = self.leaderboard_score_breakdown_url()
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Show my profile on the leaderboard")
        self.assertContains(response, "Switch back to anonymous")
        self.assertContains(response, f'href="{reverse("account_settings")}"')

    def test_one_click_deanon_shows_profile_data_and_reverts_to_anonymous(self):
        LearnerProfile.objects.update_or_create(
            user=self.user,
            defaults={
                "certificate_name": "Ada Lovelace",
                "about_me": "Building ML pipelines in Python.",
                "github_url": "https://github.com/adalovelace",
                "linkedin_url": "https://linkedin.com/in/adalovelace",
                "personal_website_url": "https://ada.example.com",
                "x_url": "https://x.com/adalovelace",
            },
        )
        self.enrollment.display_name = "Happy Boyd"
        self.enrollment.total_score = 42
        self.enrollment.position_on_leaderboard = 1
        self.enrollment.save()
        self.client.force_login(self.user)

        breakdown_url = self.leaderboard_score_breakdown_url()
        leaderboard_url = self.leaderboard_url()
        toggle_url = reverse(
            "cohort_leaderboard_toggle_public_profile",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "enrollment_id": self.enrollment.id,
            },
        )

        # Default anonymous state: pseudonym shown, profile data hidden.
        anon_breakdown = self.client.get(breakdown_url)
        self.assertContains(anon_breakdown, "Happy Boyd")
        self.assertNotContains(anon_breakdown, "Ada Lovelace")
        self.assertNotContains(anon_breakdown, "Building ML pipelines in Python.")
        self.assertNotContains(anon_breakdown, "https://github.com/adalovelace")

        anon_lb = self.client.get(leaderboard_url)
        self.assertContains(anon_lb, "Happy Boyd")
        self.assertNotContains(anon_lb, "Ada Lovelace")
        self.assertContains(anon_lb, "Show my profile on the leaderboard")

        # 1-click de-anonymize: profile name, bio, and links appear immediately.
        post_on = self.client.post(toggle_url, {"display_public_profile": "true"})
        self.assertRedirects(post_on, breakdown_url)
        self.enrollment.refresh_from_db()
        self.assertTrue(self.enrollment.display_public_profile)

        public_breakdown = self.client.get(breakdown_url)
        self.assertContains(public_breakdown, "Ada Lovelace")
        self.assertContains(public_breakdown, "Building ML pipelines in Python.")
        self.assertContains(public_breakdown, "https://github.com/adalovelace")
        self.assertContains(public_breakdown, "https://linkedin.com/in/adalovelace")
        self.assertContains(public_breakdown, "https://ada.example.com")
        self.assertContains(public_breakdown, "https://x.com/adalovelace")
        self.assertContains(public_breakdown, "Switch back to anonymous")

        public_lb = self.client.get(leaderboard_url)
        self.assertContains(public_lb, "Ada Lovelace")
        self.assertNotContains(public_lb, "Happy Boyd")
        self.assertContains(public_lb, "Switch back to anonymous")

        # Editing the account profile automatically updates the leaderboard & breakdown.
        profile = LearnerProfile.objects.get(user=self.user)
        profile.certificate_name = "Augusta Ada King"
        profile.about_me = "Updated bio from profile."
        profile.save()

        updated_lb = self.client.get(leaderboard_url)
        self.assertContains(updated_lb, "Augusta Ada King")
        self.assertNotContains(updated_lb, "Ada Lovelace")

        updated_breakdown = self.client.get(breakdown_url)
        self.assertContains(updated_breakdown, "Augusta Ada King")
        self.assertContains(updated_breakdown, "Updated bio from profile.")

        # 1-click switch back to anonymous (with next=leaderboard_url) hides profile again.
        post_off = self.client.post(
            toggle_url,
            {"display_public_profile": "false", "next": leaderboard_url},
        )
        self.assertRedirects(post_off, leaderboard_url)
        self.enrollment.refresh_from_db()
        self.assertFalse(self.enrollment.display_public_profile)

        reverted_lb = self.client.get(leaderboard_url)
        self.assertContains(reverted_lb, "Happy Boyd")
        self.assertNotContains(reverted_lb, "Augusta Ada King")

        reverted_breakdown = self.client.get(breakdown_url)
        self.assertContains(reverted_breakdown, "Happy Boyd")
        self.assertNotContains(reverted_breakdown, "Updated bio from profile.")
        self.assertNotContains(reverted_breakdown, "https://github.com/adalovelace")

    def test_deanon_falls_back_to_legacy_enrollment_display_name_when_profile_name_empty(self):
        LearnerProfile.objects.update_or_create(
            user=self.user,
            defaults={
                "certificate_name": "",
                "about_me": "Bio without certificate name",
            },
        )
        self.user.first_name = ""
        self.user.last_name = ""
        self.user.save(update_fields=["first_name", "last_name"])
        self.enrollment.display_name = "Legacy Custom Name"
        self.enrollment.display_public_profile = True
        self.enrollment.total_score = 10
        self.enrollment.position_on_leaderboard = 1
        self.enrollment.save()

        breakdown = self.client.get(self.leaderboard_score_breakdown_url())
        self.assertContains(breakdown, "Legacy Custom Name")
        self.assertContains(breakdown, "Bio without certificate name")

        lb = self.client.get(self.leaderboard_url())
        self.assertContains(lb, "Legacy Custom Name")

    def test_deanon_toggle_authorization_csrf_and_safe_redirect(self):
        other = self.create_leaderboard_enrollment("Other Student", 50, 1)
        other_toggle_url = reverse(
            "cohort_leaderboard_toggle_public_profile",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "enrollment_id": other.id,
            },
        )
        own_toggle_url = reverse(
            "cohort_leaderboard_toggle_public_profile",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "enrollment_id": self.enrollment.id,
            },
        )

        # Unauthenticated POST redirects to login.
        unauth = self.client.post(own_toggle_url, {"display_public_profile": "true"})
        self.assertEqual(unauth.status_code, 302)
        self.assertIn(reverse("login"), unauth.url)

        # Authenticated user cannot toggle someone else's enrollment (403).
        self.client.force_login(self.user)
        forbidden = self.client.post(other_toggle_url, {"display_public_profile": "true"})
        self.assertEqual(forbidden.status_code, 403)
        other.refresh_from_db()
        self.assertFalse(other.display_public_profile)

        # GET is rejected (405).
        get_resp = self.client.get(own_toggle_url)
        self.assertEqual(get_resp.status_code, 405)

        # Unsafe external next URL is ignored and falls back to breakdown URL.
        safe_redirect = self.client.post(
            own_toggle_url,
            {"display_public_profile": "true", "next": "https://evil.example/phish"},
        )
        self.assertRedirects(safe_redirect, self.leaderboard_score_breakdown_url())

        # CSRF protection is enforced.
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        csrf_rejected = csrf_client.post(own_toggle_url, {"display_public_profile": "false"})
        self.assertEqual(csrf_rejected.status_code, 403)

    def test_deanon_reflects_in_project_gallery(self):
        self.course.visible = True
        self.course.save(update_fields=["visible"])
        self.course.course.visible = True
        self.course.course.save(update_fields=["visible"])
        LearnerProfile.objects.update_or_create(
            user=self.user,
            defaults={"certificate_name": "Grace Hopper"},
        )
        self.enrollment.display_name = "Quiet Otter"
        self.enrollment.save(update_fields=["display_name"])
        project = Project.objects.create(
            course=self.course,
            slug="capstone",
            title="Capstone Project",
            state=ProjectState.COMPLETED.value,
            submission_due_date=timezone.now() - timedelta(days=2),
            peer_review_due_date=timezone.now() - timedelta(days=1),
        )
        ProjectSubmission.objects.create(
            project=project,
            student=self.user,
            enrollment=self.enrollment,
            github_link="https://github.com/example/capstone-repo",
            commit_id="0" * 40,
            passed=True,
            project_score=10,
            total_score=10,
        )
        gallery_url = reverse("all_projects")

        anon_gallery = self.client.get(gallery_url)
        self.assertEqual(anon_gallery.status_code, 200)
        self.assertContains(anon_gallery, "Quiet Otter")
        self.assertNotContains(anon_gallery, "Grace Hopper")

        self.client.force_login(self.user)
        toggle_url = reverse(
            "cohort_leaderboard_toggle_public_profile",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "enrollment_id": self.enrollment.id,
            },
        )
        self.client.post(toggle_url, {"display_public_profile": "true"})

        public_gallery = self.client.get(gallery_url)
        self.assertEqual(public_gallery.status_code, 200)
        self.assertContains(public_gallery, "Grace Hopper")
        self.assertNotContains(public_gallery, "Quiet Otter")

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
        self.assertLessEqual(len(cold), 3)
        coursework = [
            query["sql"]
            for query in cold
            if 'FROM "courses_submission"' in query["sql"]
            or 'FROM "courses_projectsubmission"' in query["sql"]
        ]
        self.assertEqual(len(coursework), 1)
        self.assertIn("UNION ALL", coursework[0])
        self.assertEqual(self._count_table_queries(cold, "courses_course_family"), 0)

        # An anonymous breakdown never reads or writes the shared breakdown
        # value (intake 2a615bbd: most records are asked for once); a
        # signed-in reader's repeat is served from it.
        with CaptureQueriesContext(connection) as warm:
            resp_warm = self.anon_client.get(url)
        self.assertEqual(resp_warm.status_code, 200)
        self.assertEqual(len(warm), len(cold))
        cache.clear()
        with CaptureQueriesContext(connection) as signed_in_cold:
            self.assertEqual(self.auth_client.get(url).status_code, 200)
        with CaptureQueriesContext(connection) as signed_in_warm:
            self.assertEqual(self.auth_client.get(url).status_code, 200)
        self.assertLess(len(signed_in_warm), len(signed_in_cold))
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
        # Cold: the first signed-in render builds the learner's shared value
        # once (one read per learner table it holds).
        self.assertLessEqual(len(auth_ctx), 22)
        self.assertEqual(self._count_table_queries(auth_ctx, "courses_course_family"), 0)
        # Warm from the anonymous visit: the cohort's projects are shared.
        self.assertEqual(self._count_table_queries(auth_ctx, "courses_project"), 0)
        self.assertLessEqual(self._count_table_queries(auth_ctx, "courses_sharedmodule"), 1)
        with CaptureQueriesContext(connection) as warm_ctx:
            warm_resp = self.auth_client.get(url)
        self.assertEqual(warm_resp.status_code, 200)
        # Warm: the learner's own rows come from the shared value, so no
        # per-learner table is read at all.
        for table in (
            "courses_enrollment",
            "courses_courseregistration",
            "courses_submission",
            "courses_projectsubmission",
            "courses_answer",
            "cb_homework_steps_homeworkdraft",
            "courses_unitreadstate",
            "courses_sharedlessonreadstate",
        ):
            self.assertEqual(self._count_table_queries(warm_ctx, table), 0, table)
        self.assertLessEqual(len(warm_ctx), 13)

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
        # _lesson_public_bundle prefetches cohort_last_deadlines + Question so
        # signed-in and warm requests pay 0 queries for them.
        # Cold module bundle (8) plus the lesson's own row (1); the module
        # bundle is shared by every lesson of the module.
        self.assertLessEqual(len(anon_ctx), 9)
        self.assertEqual(self._count_table_queries(anon_ctx, "courses_course_family"), 0)
        # _lesson_public_bundle runs cohort_last_deadlines (a UNION across
        # courses_homework and courses_project) plus the cohort projects query.
        self.assertEqual(self._count_table_queries(anon_ctx, "courses_project"), 2)
        self.assertEqual(self._count_table_queries(anon_ctx, "courses_sharedmodule"), 2)

        with CaptureQueriesContext(connection) as auth_ctx:
            auth_resp = self.auth_client.get(url)
        self.assertEqual(auth_resp.status_code, 200)
        # Cold: the first signed-in render builds the learner's shared value
        # once (one read per learner table it holds).
        self.assertLessEqual(len(auth_ctx), 21)
        self.assertEqual(self._count_table_queries(auth_ctx, "courses_course_family"), 0)
        # Warm from the anonymous visit: the cohort's projects are shared.
        self.assertEqual(self._count_table_queries(auth_ctx, "courses_project"), 0)
        self.assertLessEqual(self._count_table_queries(auth_ctx, "courses_sharedmodule"), 1)
        with CaptureQueriesContext(connection) as warm_ctx:
            warm_resp = self.auth_client.get(url)
        self.assertEqual(warm_resp.status_code, 200)
        # Warm: the learner's own rows come from the shared value, so no
        # per-learner table is read at all.
        for table in (
            "courses_enrollment",
            "courses_courseregistration",
            "courses_submission",
            "courses_projectsubmission",
            "courses_answer",
            "cb_homework_steps_homeworkdraft",
            "courses_unitreadstate",
            "courses_sharedlessonreadstate",
        ):
            self.assertEqual(self._count_table_queries(warm_ctx, table), 0, table)
        self.assertLessEqual(len(warm_ctx), 12)
