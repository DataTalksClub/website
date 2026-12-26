"""The course-management platform's root-level URLs still reach their pages.

``courses.datatalks.club`` served ``/<cohort>/leaderboard``, ``/<cohort>/homework/<slug>``,
``/register/<campaign>/`` and ``/wrapped/<year>/``.  Learners hold links in that shape (homework
reminders, registration confirmations, Wrapped pages), and a form started there before the move
posts to it.  Each answers with one permanent hop to the page that now serves it, keeps the query,
and is a 404 -- never a guess -- when nothing here serves the target.
"""

from typing import Any

from django.test import Client, TestCase, override_settings
from django.utils import timezone

from courses.models import Cohort, Course, Enrollment, Homework, Project


class LegacyCmpPathTests(TestCase):
    cohort: Cohort

    @classmethod
    def setUpTestData(cls) -> None:
        cls.cohort = Cohort.objects.create(
            title="Slash Camp 2026",
            slug="slash-camp-2026",
            description="Legacy path fixture",
            visible=True,
        )

    def assertMovedTo(self, path: str, target: str, *, status: int = 301) -> None:
        response = self.client.get(path)
        self.assertEqual(response.status_code, status, path)
        self.assertEqual(response.headers["Location"], target, path)

    def test_a_cohort_page_keeps_its_name_behind_the_courses_prefix(self) -> None:
        for legacy, canonical in {
            "/slash-camp-2026/leaderboard": "/courses/slash-camp-2026/leaderboard",
            "/slash-camp-2026/dashboard": "/courses/slash-camp-2026/dashboard",
            "/slash-camp-2026/enrollment": "/courses/slash-camp-2026/enrollment",
            "/slash-camp-2026/homework/hw1": "/courses/slash-camp-2026/homework/hw1",
            "/slash-camp-2026/homework/hw1/stats": "/courses/slash-camp-2026/homework/hw1/stats",
            "/slash-camp-2026/project/capstone": "/courses/slash-camp-2026/project/capstone",
            "/slash-camp-2026/calendar.ics": "/courses/slash-camp-2026/calendar.ics",
        }.items():
            with self.subTest(legacy=legacy):
                self.assertMovedTo(legacy, canonical)

    def test_the_family_qualified_spelling_reaches_the_same_pages(self) -> None:
        self.assertMovedTo("/slash-camp/2026/leaderboard", "/courses/slash-camp/2026/leaderboard")
        self.assertMovedTo("/slash-camp/2026/homework/hw1", "/courses/slash-camp/2026/homework/hw1")

    def test_the_query_string_survives_the_hop_byte_for_byte(self) -> None:
        self.assertMovedTo(
            "/slash-camp-2026/leaderboard?utm_source=mail&next=%2Fa%3Fb%3D1",
            "/courses/slash-camp-2026/leaderboard?utm_source=mail&next=%2Fa%3Fb%3D1",
        )

    def test_a_form_posted_to_the_old_address_is_replayed_with_its_method(self) -> None:
        """308, not 301: a 301 turns the submission into a GET and drops it."""

        client = Client(enforce_csrf_checks=True)
        response = client.post("/slash-camp-2026/homework/hw1?x=1", {"answer": "42"})

        self.assertEqual(response.status_code, 308)
        self.assertEqual(response.headers["Location"], "/courses/slash-camp-2026/homework/hw1?x=1")

    def test_a_hop_lands_on_the_page_without_a_second_redirect(self) -> None:
        response = self.client.get("/slash-camp-2026/leaderboard", follow=True)

        self.assertEqual(response.redirect_chain, [("/courses/slash-camp-2026/leaderboard", 301)])

    def test_registration_and_wrapped_move_under_courses(self) -> None:
        for legacy, canonical in {
            "/register/de-zoomcamp/": "/courses/register/de-zoomcamp/",
            "/register/de-zoomcamp/?utm_campaign=x": (
                "/courses/register/de-zoomcamp/?utm_campaign=x"
            ),
            "/register/confirm/abc123/": "/courses/register/confirm/abc123/",
            "/wrapped/2025/": "/courses/wrapped/2025",
            "/wrapped/2025/42/": "/courses/wrapped/2025/42",
        }.items():
            with self.subTest(legacy=legacy):
                self.assertMovedTo(legacy, canonical)

    def test_nothing_is_inferred_for_a_name_this_site_does_not_serve(self) -> None:
        for path in (
            "/no-such-cohort/leaderboard",
            "/slash-camp-2026/no-such-page",
            "/slash-camp/2099/leaderboard",
            "/register/",
            "/wrapped/not-a-year/",
            # Reserved prefixes and test-only fixture paths must never be captured.
            "/studio/_fixtures/high-risk/",
            "/api/v1/admin/_fixtures/bulk",
            "/studio/leaderboard",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_only_get_head_and_post_are_answered(self) -> None:
        self.assertEqual(self.client.put("/slash-camp-2026/leaderboard").status_code, 405)
        self.assertEqual(self.client.head("/slash-camp-2026/leaderboard").status_code, 301)

    def test_a_request_on_the_old_courses_host_is_sent_to_the_canonical_origin(self) -> None:
        """Added as a domain, ``courses.datatalks.club`` must not keep the learner there."""

        with override_settings(
            ALLOWED_HOSTS=["courses.datatalks.club"],
            CMP_BASE_URL="https://courses.datatalks.club",
            ACCOUNT_CANONICAL_ORIGIN="https://datatalks.club",
        ):
            for path, target in {
                "/slash-camp-2026/leaderboard?x=1": (
                    "https://datatalks.club/courses/slash-camp-2026/leaderboard?x=1"
                ),
                "/slash-camp-2026/": "https://datatalks.club/courses/slash-camp",
                "/register/de-zoomcamp/": "https://datatalks.club/courses/register/de-zoomcamp/",
            }.items():
                with self.subTest(path=path):
                    response = self.client.get(path, HTTP_HOST="courses.datatalks.club")
                    self.assertEqual(response.status_code, 301)
                    self.assertEqual(response.headers["Location"], target)


class LegacyCmpAliasParityTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        ai_family = Course.objects.create(
            slug="ai-dev-tools-zoomcamp",
            title="AI Dev Tools Zoomcamp",
            visible=True,
        )
        Cohort.objects.create(
            course=ai_family,
            identifier="2025",
            year=2025,
            slug="ai-dev-tools-zoomcamp-2025",
            title="AI Dev Tools 2025",
            visible=True,
        )
        ai_2026 = Cohort.objects.create(
            course=ai_family,
            identifier="2026",
            year=2026,
            slug="ai-dev-tools-zoomcamp-2026",
            title="AI Dev Tools 2026",
            visible=True,
        )
        now = timezone.now()
        Homework.objects.create(
            course=ai_2026,
            slug="hw1",
            title="Homework 1",
            due_date=now,
        )
        Project.objects.create(
            course=ai_2026,
            slug="project2",
            title="Project 2",
            submission_due_date=now,
            peer_review_due_date=now,
        )

        llm_family = Course.objects.create(
            slug="llm-zoomcamp",
            title="LLM Zoomcamp",
            visible=True,
        )
        llm_2024 = Cohort.objects.create(
            course=llm_family,
            identifier="2024",
            year=2024,
            slug="llm-zoomcamp-2024",
            title="LLM Zoomcamp 2024",
            visible=True,
        )
        Homework.objects.create(course=llm_2024, slug="hw1", title="HW 1", due_date=now)
        llm_2026 = Cohort.objects.create(
            course=llm_family,
            identifier="2026",
            year=2026,
            slug="llm-zoomcamp-2026",
            title="LLM Zoomcamp 2026",
            visible=True,
        )
        Homework.objects.create(
            course=llm_2026, slug="homework-01", title="Homework 1", due_date=now
        )

        de_family = Course.objects.create(
            slug="de-zoomcamp",
            title="Data Engineering Zoomcamp",
            visible=True,
        )
        de_2024 = Cohort.objects.create(
            course=de_family,
            identifier="2024",
            year=2024,
            slug="de-zoomcamp-2024",
            title="DE Zoomcamp 2024",
            visible=True,
        )
        Homework.objects.create(
            course=de_2024,
            slug="leaderboard",
            title="Leaderboard Homework",
            due_date=now,
        )
        Project.objects.create(
            course=de_2024,
            slug="project1",
            title="Project 1",
            submission_due_date=now,
            peer_review_due_date=now,
        )

        genmedia_family = Course.objects.create(
            slug="production-ai-agents-generative-media",
            title="Generative Media",
            visible=True,
        )
        genmedia_2026 = Cohort.objects.create(
            course=genmedia_family,
            identifier="2026",
            year=2026,
            slug="production-ai-agents-generative-media-2026",
            title="Generative Media 2026",
            visible=True,
        )
        Homework.objects.create(
            course=genmedia_2026, slug="module1", title="Module 1", due_date=now
        )
        Project.objects.create(
            course=genmedia_2026,
            slug="project-attempt-1",
            title="Capstone",
            submission_due_date=now,
            peer_review_due_date=now,
        )

    def test_ai_dev_tools_old_cohort_prefixes_resolve_to_canonical_destinations(self) -> None:
        cases = {
            "/ai-dev-tools/": "/courses/ai-dev-tools-zoomcamp",
            "/ai-dev-tools-2025/": "/courses/ai-dev-tools-zoomcamp",
            "/ai-dev-tools-2026/": "/courses/ai-dev-tools-zoomcamp",
            "/ai-dev-tools-2026/calendar.ics": "/courses/ai-dev-tools-zoomcamp/2026/calendar.ics",
            "/ai-dev-tools-2026/dashboard": "/courses/ai-dev-tools-zoomcamp/2026/dashboard",
            "/ai-dev-tools-2026/leaderboard": "/courses/ai-dev-tools-zoomcamp/2026/leaderboard",
            "/ai-dev-tools-2026/homework/hw1": "/courses/ai-dev-tools-zoomcamp/2026/homework/hw1",
            "/ai-dev-tools-2026/homework/hw1/stats": (
                "/courses/ai-dev-tools-zoomcamp/2026/homework/hw1/stats"
            ),
            "/ai-dev-tools-2026/project/project2": (
                "/courses/ai-dev-tools-zoomcamp/2026/project/project2"
            ),
            "/ai-dev-tools-2026/project/project2/list": (
                "/courses/ai-dev-tools-zoomcamp/2026/project/project2/list"
            ),
            "/ai-dev-tools-2026/projects?utm_source=test": (
                "/courses/projects?course=ai-dev-tools-zoomcamp&cohort=2026&utm_source=test"
            ),
        }
        for legacy, target in cases.items():
            with self.subTest(legacy=legacy):
                response = self.client.get(legacy, follow=False)
                self.assertEqual(response.status_code, 301, legacy)
                self.assertEqual(response.headers["Location"], target, legacy)

    def test_generative_media_unsuffixed_cohort_aliases_resolve(self) -> None:
        cases = {
            "/production-ai-agents-generative-media/": (
                "/courses/production-ai-agents-generative-media"
            ),
            "/production-ai-agents-generative-media/calendar.ics": (
                "/courses/production-ai-agents-generative-media/2026/calendar.ics"
            ),
            "/production-ai-agents-generative-media/leaderboard": (
                "/courses/production-ai-agents-generative-media/2026/leaderboard"
            ),
            "/production-ai-agents-generative-media/homework/module1": (
                "/courses/production-ai-agents-generative-media/2026/homework/module1"
            ),
            "/production-ai-agents-generative-media/project/capstone": (
                "/courses/production-ai-agents-generative-media/2026/project/project-attempt-1"
            ),
        }
        for legacy, target in cases.items():
            with self.subTest(legacy=legacy):
                response = self.client.get(legacy, follow=False)
                self.assertEqual(response.status_code, 301, legacy)
                self.assertEqual(response.headers["Location"], target, legacy)

    def test_homework_aliases_resolve_only_when_target_exists_and_preserve_existing_slugs(
        self,
    ) -> None:
        r_2026 = self.client.get("/llm-zoomcamp-2026/homework/hw1?utm_source=mail", follow=False)
        self.assertEqual(r_2026.status_code, 301)
        self.assertEqual(
            r_2026.headers["Location"],
            "/courses/llm-zoomcamp/2026/homework/homework-01?utm_source=mail",
        )

        # 2024 actually has hw1, so it must NOT be rewritten to homework-01.
        r_2024 = self.client.get("/llm-zoomcamp-2024/homework/hw1", follow=False)
        self.assertEqual(r_2024.status_code, 301)
        self.assertEqual(r_2024.headers["Location"], "/courses/llm-zoomcamp/2024/homework/hw1")

        # Nonexistent homework on a cohort with homeworks stays a true 404.
        r_missing = self.client.get("/llm-zoomcamp-2026/homework/nonexistent", follow=False)
        self.assertEqual(r_missing.status_code, 404)

    def test_repository_name_family_alias_lands_on_de_zoomcamp_in_one_hop(self) -> None:
        # Answer engines cite /courses/data-engineering-zoomcamp/ (OpenAEO 2026-12-14).
        for alias in (
            "/courses/data-engineering-zoomcamp/",
            "/courses/data-engineering-zoomcamp",
        ):
            with self.subTest(alias=alias):
                response = self.client.get(alias, follow=True)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.redirect_chain, [("/courses/de-zoomcamp", 301)])

    def test_machine_learning_zoomcamp_redirects_to_ml_zoomcamp_in_one_hop(self) -> None:
        family = Course.objects.create(
            slug="ml-zoomcamp",
            title="Machine Learning Zoomcamp",
            visible=True,
        )
        Cohort.objects.create(
            course=family,
            identifier="2026",
            year=2026,
            slug="ml-zoomcamp-2026",
            title="ML Zoomcamp 2026",
            visible=True,
        )

        response = self.client.get("/courses/machine-learning-zoomcamp", follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.redirect_chain, [("/courses/ml-zoomcamp", 301)])

    def test_de_zoomcamp_homework_leaderboard_projects_and_project_list_arrive_200(self) -> None:
        r_hw_lb = self.client.get("/de-zoomcamp-2024/homework/leaderboard", follow=True)
        self.assertEqual(r_hw_lb.status_code, 200)
        self.assertEqual(
            r_hw_lb.redirect_chain,
            [("/courses/de-zoomcamp/2024/homework/leaderboard", 301)],
        )

        r_projects = self.client.get("/de-zoomcamp-2024/projects", follow=True)
        self.assertEqual(r_projects.status_code, 200)
        self.assertEqual(
            r_projects.redirect_chain,
            [("/courses/projects?course=de-zoomcamp&cohort=2024", 301)],
        )

        r_proj_list = self.client.get("/de-zoomcamp-2024/project/project1/list", follow=True)
        self.assertEqual(r_proj_list.status_code, 200)
        self.assertEqual(
            r_proj_list.redirect_chain,
            [("/courses/de-zoomcamp-2024/project/project1/list", 301)],
        )


class LegacyRedirectSlugMapTests(TestCase):
    """Repeat legacy redirects answer from the in-process slug map (intake 14588913)."""

    cohort: Cohort

    @classmethod
    def setUpTestData(cls) -> None:
        cls.cohort = Cohort.objects.create(
            title="Map Camp 2026", slug="map-camp-2026", description="Slug map", visible=True
        )

    def _repeat_runs_no_statement(self, path: str, target: str) -> None:
        first = self.client.get(path)
        self.assertEqual(first.status_code, 301, path)
        with self.assertNumQueries(0):
            again = self.client.get(path)
        self.assertEqual(again.status_code, 301, path)
        self.assertEqual(again.headers["Location"], target, path)
        self.assertEqual(again.headers["Cache-Control"], "public, max-age=300", path)

    def test_leaderboard_aliases_repeat_without_a_statement_and_send_cache_control(self) -> None:
        family = self.cohort.course.slug
        identifier = self.cohort.identifier
        self._repeat_runs_no_statement(
            "/map-camp-2026/leaderboard/12/", "/courses/map-camp-2026/leaderboard/12/"
        )
        self._repeat_runs_no_statement(
            "/map-camp-2026/leaderboard", "/courses/map-camp-2026/leaderboard"
        )
        self._repeat_runs_no_statement(
            f"/{family}/{identifier}/leaderboard",
            f"/courses/{family}/{identifier}/leaderboard",
        )

    def test_legacy_course_redirect_repeats_without_a_statement(self) -> None:
        family = self.cohort.course.slug
        self._repeat_runs_no_statement("/map-camp-2026/", f"/courses/{family}")

    def test_a_changed_slug_redirects_correctly_within_ten_minutes(self) -> None:
        from unittest import mock

        from core import ttl_cache
        from courses.views.course_aliases import SLUG_MAP_TTL_SECONDS

        family = self.cohort.course.slug
        self.assertEqual(self.client.get("/map-camp-2026/").status_code, 301)
        # A rename another worker made: no write signal reaches this process.
        Cohort.objects.filter(pk=self.cohort.pk).update(slug="map-camp-2026-renamed")
        self.assertLessEqual(SLUG_MAP_TTL_SECONDS, 600)
        later = ttl_cache._monotonic() + SLUG_MAP_TTL_SECONDS + 1
        with mock.patch.object(ttl_cache, "_monotonic", return_value=later):
            self.assertEqual(self.client.get("/map-camp-2026/").status_code, 404)
            self.assertEqual(self.client.get("/map-camp-2026/leaderboard").status_code, 404)
            moved = self.client.get("/map-camp-2026-renamed/leaderboard/3/")
        self.assertEqual(moved.status_code, 301)
        self.assertEqual(moved.headers["Location"], "/courses/map-camp-2026-renamed/leaderboard/3/")
        self.assertEqual(
            self.client.get("/map-camp-2026-renamed/").headers["Location"], f"/courses/{family}"
        )

    def test_a_rename_saved_in_this_worker_applies_at_once(self) -> None:
        self.assertEqual(self.client.get("/map-camp-2026/").status_code, 301)
        self.cohort.slug = "map-camp-2026-saved"
        self.cohort.save()
        self.assertEqual(self.client.get("/map-camp-2026/").status_code, 404)
        self.assertEqual(self.client.get("/map-camp-2026-saved/").status_code, 301)


class LegacyHomeworkAndLeaderboardCacheTests(TestCase):
    """Repeat anonymous hits to legacy homework and leaderboard redirects execute 0 SQL."""

    ml_family: Course
    ml_cohort: Cohort
    llm_family: Course
    llm_cohort: Cohort
    student: Any
    enrollment: Enrollment

    @classmethod
    def setUpTestData(cls) -> None:
        from django.contrib.auth import get_user_model

        now = timezone.now()
        cls.ml_family = Course.objects.create(
            slug="ml-zoomcamp",
            title="ML Zoomcamp",
            visible=True,
        )
        cls.ml_cohort = Cohort.objects.create(
            course=cls.ml_family,
            identifier="2026",
            year=2026,
            slug="ml-zoomcamp-2026",
            title="ML Zoomcamp 2026",
            visible=True,
        )
        Homework.objects.create(
            course=cls.ml_cohort,
            slug="hw01",
            title="Homework 1",
            due_date=now,
        )

        cls.llm_family = Course.objects.create(
            slug="llm-zoomcamp",
            title="LLM Zoomcamp",
            visible=True,
        )
        cls.llm_cohort = Cohort.objects.create(
            course=cls.llm_family,
            identifier="2026",
            year=2026,
            slug="llm-zoomcamp-2026",
            title="LLM Zoomcamp 2026",
            visible=True,
        )
        Homework.objects.create(
            course=cls.llm_cohort,
            slug="homework-01",
            title="Homework 1",
            due_date=now,
        )

        user_model = get_user_model()
        cls.student = user_model.objects.create_user(
            username="legacy-lb-student",
            email="legacy-lb-student@example.invalid",
        )
        cls.enrollment = Enrollment.objects.create(
            student=cls.student,
            course=cls.ml_cohort,
            display_name="Cached Otter",
            total_score=10,
        )

    def test_legacy_homework_redirects_and_404s_execute_zero_sql_on_repeat(self) -> None:
        from courses.views import course_aliases

        redirects = {
            "/ml-zoomcamp-2026/homework/hw01": "/courses/ml-zoomcamp/2026/homework/hw01",
            "/llm-zoomcamp-2026/homework/hw1?utm_source=mail": (
                "/courses/llm-zoomcamp/2026/homework/homework-01?utm_source=mail"
            ),
        }
        for source, target in redirects.items():
            first = self.client.get(source, follow=False)
            self.assertEqual(first.status_code, 301, source)
            self.assertEqual(first.headers["Location"], target, source)

        # Warm error-page chrome once so 404 template rendering has warm site chrome.
        self.assertEqual(
            self.client.get("/llm-zoomcamp-2026/homework/nonexistent", follow=False).status_code,
            404,
        )

        # Same-worker repeat hits execute 0 SQL.
        for source, target in redirects.items():
            with self.subTest(phase="warm-worker", source=source):
                with self.assertNumQueries(0):
                    again = self.client.get(source, follow=False)
                self.assertEqual(again.status_code, 301)
                self.assertEqual(again.headers["Location"], target)
        with self.assertNumQueries(0):
            self.assertEqual(
                self.client.get(
                    "/llm-zoomcamp-2026/homework/nonexistent", follow=False
                ).status_code,
                404,
            )

        # Cold-worker repeat hits (local MonotonicTTLCache cleared, shared tier warm) execute 0 SQL.
        course_aliases._SLUG_MAP.clear()
        for source, target in redirects.items():
            with self.subTest(phase="cold-worker", source=source):
                with self.assertNumQueries(0):
                    cold = self.client.get(source, follow=False)
                self.assertEqual(cold.status_code, 301)
                self.assertEqual(cold.headers["Location"], target)
        course_aliases._SLUG_MAP.clear()
        with self.assertNumQueries(0):
            self.assertEqual(
                self.client.get(
                    "/llm-zoomcamp-2026/homework/nonexistent", follow=False
                ).status_code,
                404,
            )

        # Adding a homework invalidates both tiers immediately.
        Homework.objects.create(
            course=self.ml_cohort,
            slug="hw02",
            title="Homework 2",
            due_date=timezone.now(),
        )
        added = self.client.get("/ml-zoomcamp-2026/homework/hw02", follow=False)
        self.assertEqual(added.status_code, 301)
        self.assertEqual(added.headers["Location"], "/courses/ml-zoomcamp/2026/homework/hw02")

    def test_legacy_leaderboard_breakdown_redirects_and_404s_execute_zero_sql_on_repeat(
        self,
    ) -> None:
        from django.contrib.auth import get_user_model

        from courses.models import Enrollment
        from courses.views import course_aliases

        valid_path = f"/courses/ml-zoomcamp-2026/leaderboard/{self.enrollment.id}/?utm_source=x"
        canonical_target = (
            f"/courses/ml-zoomcamp/2026/leaderboard/{self.enrollment.id}/?utm_source=x"
        )

        first = self.client.get(valid_path, follow=False)
        self.assertEqual(first.status_code, 301)
        self.assertEqual(first.headers["Location"], canonical_target)

        missing_paths = (
            "/courses/ml-zoomcamp-2026/leaderboard/99999999/",
            f"/courses/ml-zoomcamp/leaderboard/{self.enrollment.id}/",
            "/courses/unknown-cohort-slug/leaderboard/1/",
        )
        for missing_path in missing_paths:
            self.assertEqual(self.client.get(missing_path, follow=False).status_code, 404)

        # Same-worker repeat hits: 0 SQL for both 301 and 404.
        with self.assertNumQueries(0):
            again = self.client.get(valid_path, follow=False)
        self.assertEqual(again.status_code, 301)
        self.assertEqual(again.headers["Location"], canonical_target)
        for missing_path in missing_paths:
            with self.subTest(phase="warm-worker-404", path=missing_path):
                with self.assertNumQueries(0):
                    self.assertEqual(self.client.get(missing_path, follow=False).status_code, 404)

        # Cold-worker repeat hits (local caches cleared, shared tier warm): 0 SQL.
        course_aliases._SLUG_MAP.clear()
        course_aliases._COHORT_ENROLLMENT_IDS.clear()
        with self.assertNumQueries(0):
            cold = self.client.get(valid_path, follow=False)
        self.assertEqual(cold.status_code, 301)
        self.assertEqual(cold.headers["Location"], canonical_target)

        for missing_path in missing_paths:
            course_aliases._SLUG_MAP.clear()
            course_aliases._COHORT_ENROLLMENT_IDS.clear()
            with self.subTest(phase="cold-worker-404", path=missing_path):
                with self.assertNumQueries(0):
                    self.assertEqual(self.client.get(missing_path, follow=False).status_code, 404)

        # Creating a new enrollment invalidates the cached set immediately.
        other_user = get_user_model().objects.create_user(
            username="legacy-lb-student-2",
            email="legacy-lb-student-2@example.invalid",
        )
        new_enrollment = Enrollment.objects.create(
            student=other_user,
            course=self.ml_cohort,
            display_name="Fresh Heron",
            total_score=5,
        )
        fresh = self.client.get(
            f"/courses/ml-zoomcamp-2026/leaderboard/{new_enrollment.id}/",
            follow=False,
        )
        self.assertEqual(fresh.status_code, 301)
        self.assertEqual(
            fresh.headers["Location"],
            f"/courses/ml-zoomcamp/2026/leaderboard/{new_enrollment.id}/",
        )
