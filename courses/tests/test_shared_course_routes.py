"""Delivery context resolution and shared course route tests (W4)."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from courses.models import (
    Cohort,
    CohortSharedModule,
    Course,
    CurriculumSource,
    DeliveryMode,
    Enrollment,
    Homework,
    SharedCurriculum,
    SharedLesson,
    SharedModule,
)
from courses.registration import render_markdown
from courses.services.course_context import (
    resolve_delivery_context,
)

SHA = "a" * 40
CHECKSUM = "b" * 64
ARCHIVE_SHA = "c" * 40


def provenance(content_id: str, path: str) -> dict[str, str]:
    return {
        "source_content_id": content_id,
        "source_path": path,
        "source_commit_sha": SHA,
        "source_checksum": CHECKSUM,
    }


class SharedWorldTestCase(TestCase):
    """One course with a shared graph and two cohorts (2026 + self-paced)."""

    def setUp(self) -> None:
        super().setUp()
        self.course = Course.objects.create(slug="llm-zoomcamp", title="LLM Zoomcamp")
        self.shared = SharedCurriculum.objects.create(
            course=self.course,
            parser_version="course-repository-v2",
            **provenance("11111111-1111-4111-8111-111111111111", "course.yaml"),
        )
        self.module = SharedModule.objects.create(
            curriculum=self.shared,
            position=0,
            slug="01-agentic-rag",
            title="Agentic RAG",
            **provenance("22222222-2222-4222-8222-222222222222", "01-agentic-rag/module.yaml"),
        )
        self.lesson = SharedLesson.objects.create(
            module=self.module,
            position=0,
            slug="01-lesson",
            title="Introduction",
            content_markdown="# Introduction\n",
            rendered_html="<h2>Introduction</h2>\n",
            **provenance("33333333-3333-4333-8333-333333333333", "01-agentic-rag/01-lesson.md"),
        )
        self.cohort_2026 = Cohort.objects.create(
            course=self.course,
            slug="llm-zoomcamp-2026",
            title="LLM Zoomcamp 2026",
            description="live",
            identifier="2026",
            year=2026,
            curriculum_format="shared",
            delivery_mode=DeliveryMode.LIVE,
        )
        self.cohort_2026.shared_curriculum = self.shared
        self.cohort_2026.save()
        self.homework = Homework.objects.create(
            course=self.cohort_2026,
            slug="hw1",
            title="Homework 1",
            due_date=timezone.now() + timedelta(days=7),
        )
        CohortSharedModule.objects.create(
            cohort=self.cohort_2026,
            shared_module=self.module,
            position=0,
            terminal_homework=self.homework,
        )
        self.cohort_self_paced = Cohort.objects.create(
            course=self.course,
            slug="llm-zoomcamp-self-paced",
            title="LLM Zoomcamp Self-Paced",
            description="self paced",
            identifier="self-paced",
            year=2027,
            curriculum_format="shared",
            delivery_mode=DeliveryMode.SELF_PACED,
        )
        self.cohort_self_paced.shared_curriculum = self.shared
        self.cohort_self_paced.save()

    def end_cohort(self) -> None:
        """The 2026 cohort is over: its homework is scored, nothing is open."""

        self.homework.state = "SC"
        self.homework.save(update_fields=["state"])

    def run_cohort(self) -> None:
        """Make the 2026 cohort a running one: started a week ago, homework due ahead."""

        self.cohort_2026.start_date = timezone.localdate() - timedelta(days=7)
        self.cohort_2026.save()

    def module_url(self) -> str:
        return reverse(
            "shared_module",
            kwargs={"course_slug": self.course.slug, "module_slug": self.module.slug},
        )

    def lesson_url(self) -> str:
        return reverse(
            "shared_lesson",
            kwargs={
                "course_slug": self.course.slug,
                "module_slug": self.module.slug,
                "lesson_slug": self.lesson.slug,
            },
        )


class DeliveryContextTests(SharedWorldTestCase):
    def test_sole_enrollment_is_used_without_query(self) -> None:
        user = Enrollment.objects.create(
            student=get_user_model().objects.create_user(username="solo"),
            course=self.cohort_2026,
        ).student
        request = self.client.get(self.module_url()).wsgi_request
        request.user = user
        context = resolve_delivery_context(request, self.course)

        self.assertEqual(context.source, "sole_enrollment")
        self.assertEqual(context.cohort.pk, self.cohort_2026.pk)
        self.assertIsNotNone(context.enrollment)

    def test_multiple_enrollments_view_the_newest_own_cohort(self) -> None:
        user = get_user_model().objects.create_user(username="multi")
        Enrollment.objects.create(student=user, course=self.cohort_2026)
        Enrollment.objects.create(student=user, course=self.cohort_self_paced)
        request = self.client.get(self.module_url()).wsgi_request
        request.user = user
        context = resolve_delivery_context(request, self.course)

        self.assertEqual(context.source, "newest_enrollment")
        self.assertEqual(context.cohort, self.cohort_self_paced)
        self.assertTrue(context.has_multiple_enrollments)

    def test_anonymous_context_stays_cache_eligible(self) -> None:
        request = self.client.get(self.module_url()).wsgi_request
        context = resolve_delivery_context(request, self.course)

        self.assertEqual(context.source, "none")
        self.assertFalse(context.varies_response)


class SharedRouteTests(SharedWorldTestCase):
    def test_shared_module_page_renders_anonymously(self) -> None:
        self.end_cohort()
        response = self.client.get(self.module_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Agentic RAG")
        self.assertContains(response, self.lesson.title)
        self.assertNotIn("cohort=", response.get("Cache-Control", ""))

        # No cohort is running: this is the self-paced page.  The homework is
        # content -- named, with no cohort, deadline or status.
        self.assertNotContains(response, "How are you taking this course?")
        self.assertNotContains(response, "Choose a delivery")
        self.assertContains(response, self.homework.title)
        self.assertTrue(response.context["rail_self_paced"])
        self.assertNotContains(response, "2026 cohort")
        self.assertNotContains(response, "status-pill")
        self.assertContains(response, "practice, not graded")

    def test_running_cohort_names_its_homework_deadline(self) -> None:
        from datetime import UTC, datetime

        instant = datetime(2026, 12, 14, 23, 59, 59, tzinfo=UTC)
        self.enterContext(
            patch.object(timezone, "now", return_value=instant - timedelta(minutes=10))
        )
        self.run_cohort()
        self.homework.due_date = instant
        self.homework.state = "OP"
        self.homework.save(update_fields=["due_date", "state"])

        response = self.client.get(self.module_url())
        body = response.content.decode()

        self.assertFalse(response.context["rail_self_paced"])
        self.assertContains(response, self.homework.title)
        self.assertContains(response, "2026 cohort")
        self.assertIn('data-local-deadline="schedule"', body)
        self.assertIn(f'data-deadline="{instant.isoformat()}"', body)
        self.assertIn("Mon 14 Dec 2026, 23:59", body)
        self.assertIn("Deadlines are shown in your timezone.", body)
        self.assertIn("time_left.js", body)

        # Lesson page rail carries the same localized timestamp and countdown hook.
        lesson_resp = self.client.get(self.lesson_url())
        lesson_body = lesson_resp.content.decode()
        self.assertIn('data-local-deadline="schedule"', lesson_body)
        self.assertIn(f'data-deadline="{instant.isoformat()}"', lesson_body)
        self.assertIn("time_left.js", lesson_body)

        # Signed-in learners receive server-rendered timestamps in preferred_timezone.
        from django.contrib.auth import get_user_model

        user = get_user_model().objects.create_user(
            username="tz-module@example.invalid",
            email="tz-module@example.invalid",
            password="test-password-123",
            preferred_timezone="Asia/Kolkata",
        )
        self.client.force_login(user)
        kolkata_body = self.client.get(self.module_url()).content.decode()
        self.assertIn("Tue 15 Dec 2026, 05:29", kolkata_body)
        self.assertIn("GMT+05:30 Asia/Kolkata", kolkata_body)

        user.preferred_timezone = "Europe/Berlin"
        user.save(update_fields=["preferred_timezone"])
        berlin_body = self.client.get(self.module_url()).content.decode()
        self.assertIn("Tue 15 Dec 2026, 00:59", berlin_body)
        self.assertIn("GMT+01:00 Europe/Berlin", berlin_body)

        # A future homework shows its opening time and drops the due countdown.
        self.homework.state = "CL"
        self.homework.starts_at = instant - timedelta(minutes=5)
        self.homework.save(update_fields=["state", "starts_at"])
        upcoming_body = self.client.get(self.module_url()).content.decode()
        self.assertIn("Opens <time", upcoming_body)
        self.assertIn("Tue 15 Dec 2026, 00:54 GMT+01:00</time>", upcoming_body)
        self.assertNotIn('class="status-pill status-pill-wait">Closed', upcoming_body)
        self.assertNotIn("Closed — not submitted", upcoming_body)
        self.assertNotIn(f'data-deadline="{instant.isoformat()}"', upcoming_body)

    def test_shared_lesson_page_renders_and_links_siblings(self) -> None:
        SharedLesson.objects.create(
            module=self.module,
            position=1,
            slug="02-practice",
            title="Practice",
            rendered_html="<h2>Practice</h2>",
            **provenance("34444444-4444-4444-8444-444444444444", "01-agentic-rag/02-practice.md"),
        )
        response = self.client.get(self.lesson_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Practice")

    def test_two_segment_cohort_path_renders_directly_no_redirect(self) -> None:
        """The bare two-segment path is already the canonical cohort page.

        It used to one-hop redirect to a ``cohorts/<identifier>`` namespace
        (canonical 2026-09-07 to 2026-09-15); that namespace is retired now,
        so the bare path renders the cohort page directly instead.
        """

        canonical = reverse(
            "cohort",
            kwargs={
                "course_slug": self.course.slug,
                "cohort_identifier": self.cohort_2026.identifier,
            },
        )
        self.assertEqual(canonical, f"/courses/{self.course.slug}/{self.cohort_2026.identifier}")
        response = self.client.get(canonical)

        self.assertEqual(response.status_code, 200)

    def test_canonical_cohort_page_renders(self) -> None:
        response = self.client.get(
            reverse(
                "cohort",
                kwargs={
                    "course_slug": self.course.slug,
                    "cohort_identifier": self.cohort_2026.identifier,
                },
            )
        )

        self.assertEqual(response.status_code, 200)

    def test_canonical_cohort_page_renders_its_shared_modules(self) -> None:
        """A shared-format cohort's placements render on its own landing page.

        Regression test: the cohort page used to only understand the
        modules-format curriculum flow, so a shared-format cohort with real
        ``CohortSharedModule`` placements silently fell back to the legacy
        homework-table rendering and showed no module at all.
        """

        response = self.client.get(
            reverse(
                "cohort",
                kwargs={
                    "course_slug": self.course.slug,
                    "cohort_identifier": self.cohort_2026.identifier,
                },
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["is_module_curriculum"])
        flow = response.context["curriculum_flow"]
        self.assertEqual(len(flow), 1)
        self.assertEqual(flow[0].kind, "module")
        self.assertEqual(flow[0].module.pk, self.module.pk)
        self.assertIn("overview_markdown", flow[0].module.get_deferred_fields())
        self.assertIs(flow[0].homework, response.context["homeworks"][0])
        self.assertContains(response, self.module.title)
        self.assertContains(
            response,
            reverse(
                "shared_module",
                kwargs={"course_slug": self.course.slug, "module_slug": self.module.slug},
            ),
        )

    def test_self_paced_timeline_loads_only_shared_module_summary(self) -> None:
        response = self.client.get(reverse("cohort", args=[self.course.slug, "self-paced"]))

        self.assertContains(response, self.module.title)
        entry = response.context["curriculum_flow"][0]
        self.assertEqual(entry.module.pk, self.module.pk)
        self.assertIn("overview_markdown", entry.module.get_deferred_fields())

    def test_cohort_page_module_link_is_the_clean_module_path(self) -> None:
        """The cohort page links the cohort-free module page.

        The module page resolves the reader's own cohort from their
        enrollment: nothing is carried in a query or the session.
        """

        self.run_cohort()
        user = get_user_model().objects.create_user(username="cohort-visitor")
        Enrollment.objects.create(student=user, course=self.cohort_2026)
        self.client.force_login(user)

        response = self.client.get(
            reverse(
                "cohort",
                kwargs={
                    "course_slug": self.course.slug,
                    "cohort_identifier": self.cohort_2026.identifier,
                },
            )
        )
        flow = response.context["curriculum_flow"]
        self.assertEqual(flow[0].url, self.module_url())

        module_response = self.client.get(flow[0].url)
        self.assertEqual(module_response.status_code, 200)
        self.assertEqual(module_response.context["delivery_cohort"], self.cohort_2026)
        self.assertNotContains(module_response, "Open the cohort page")
        self.assertNotContains(module_response, "How are you taking this course?")

        # The resolved cohort also unlocks this module's own terminal homework
        # in the course rail -- a shared module's real homework
        # assignment is one cohort's placement, not something that exists
        # independent of a resolved delivery.
        self.assertEqual(module_response.context["rail_homework"], self.homework)
        self.assertContains(module_response, self.homework.title)
        self.assertContains(
            module_response,
            reverse(
                "cohort_homework",
                kwargs={
                    "course_slug": self.course.slug,
                    "cohort_identifier": self.cohort_2026.identifier,
                    "homework_slug": self.homework.slug,
                },
            ),
        )

    def test_unknown_cohort_identifier_is_a_real_404(self) -> None:
        response = self.client.get(
            reverse(
                "cohort",
                kwargs={"course_slug": self.course.slug, "cohort_identifier": "2099"},
            )
        )

        self.assertEqual(response.status_code, 404)

    def test_unknown_module_and_unknown_identifier_are_404(self) -> None:
        self.assertEqual(
            self.client.get(f"/courses/{self.course.slug}/99-not-a-module").status_code,
            404,
        )
        self.assertEqual(
            self.client.get(f"/courses/{self.course.slug}/2026/01-lesson").status_code,
            404,
        )

    def test_clean_anonymous_lesson_stays_public_cache_eligible(self) -> None:
        response = self.client.get(self.lesson_url())

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("no-store", response.get("Cache-Control", ""))

    def test_self_paced_page_promises_no_deadlines(self) -> None:
        self.end_cohort()
        user = get_user_model().objects.create_user(username="self-paced-reader")
        Enrollment.objects.create(student=user, course=self.cohort_self_paced)
        self.client.force_login(user)
        response = self.client.get(self.lesson_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["delivery_cohort"], self.cohort_self_paced)
        self.assertTrue(response.context["rail_self_paced"])
        # The homework is content: its title, with no deadline and no status.
        self.assertContains(response, "Homework 1")
        self.assertNotContains(response, 'class="rail-unit-due"')
        self.assertNotContains(response, 'class="status-pill')

    def test_a_cohort_visit_leaves_nothing_in_the_session(self) -> None:
        user = get_user_model().objects.create_user(username="two-cohorts")
        Enrollment.objects.create(student=user, course=self.cohort_2026)
        Enrollment.objects.create(student=user, course=self.cohort_self_paced)
        self.client.force_login(user)
        self.client.get(reverse("cohort", args=[self.course.slug, "2026"]))

        self.assertFalse(
            [key for key in self.client.session.keys() if key.startswith("course-context")]
        )
        self.assertNotContains(self.client.get(self.module_url()), "Viewing as")

    def test_authenticated_read_never_creates_an_enrollment(self) -> None:
        user = get_user_model().objects.create_user(username="window-shopper")
        self.client.force_login(user)
        url = reverse(
            "cohort_homework",
            kwargs={
                "course_slug": self.course.slug,
                "cohort_identifier": self.cohort_2026.identifier,
                "homework_slug": self.homework.slug,
            },
        )

        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Enrollment.objects.filter(student=user, course=self.cohort_2026).exists())

    def test_copied_url_for_a_different_cohort_grants_nothing(self) -> None:
        user = get_user_model().objects.create_user(username="copied-link")
        Enrollment.objects.create(student=user, course=self.cohort_self_paced)
        self.client.force_login(user)
        url = reverse(
            "cohort_homework",
            kwargs={
                "course_slug": self.course.slug,
                "cohort_identifier": self.cohort_2026.identifier,
                "homework_slug": self.homework.slug,
            },
        )

        response = self.client.get(url)

        # The read renders (public assignment statements are readable), but no
        # enrollment in the path's cohort may appear as a side effect.
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Enrollment.objects.filter(student=user, course=self.cohort_2026).exists())


class LessonExternalLinkTests(SharedWorldTestCase):
    """External destinations on the lesson page open in a new tab; internal ones don't."""

    def test_external_link_in_the_lesson_body_opens_in_a_new_tab(self) -> None:
        self.lesson.content_markdown = (
            "See the [external docs](https://docs.example.com/guide) and the "
            "[module overview](/courses/llm-zoomcamp/01-agentic-rag)."
        )
        self.lesson.rendered_html = render_markdown(self.lesson.content_markdown)
        self.lesson.save(update_fields=("content_markdown", "rendered_html"))

        response = self.client.get(self.lesson_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            '<a href="https://docs.example.com/guide" target="_blank" '
            'rel="noopener noreferrer">external docs</a>',
        )
        self.assertContains(
            response,
            '<a href="/courses/llm-zoomcamp/01-agentic-rag">module overview</a>',
        )

    def test_lesson_video_player_renders_when_video_url_is_set(self) -> None:
        self.lesson.video_url = "https://youtu.be/ssxOBJDUdYw"
        self.lesson.save(update_fields=("video_url",))

        response = self.client.get(self.lesson_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'src="https://www.youtube.com/embed/ssxOBJDUdYw"')
        self.assertContains(response, 'href="https://www.youtube.com/watch?v=ssxOBJDUdYw"')
        self.assertContains(response, "Watch on YouTube")

    def test_lesson_video_player_omitted_for_non_youtube_url(self) -> None:
        self.lesson.video_url = "https://videos.example.invalid/watch?v=abc123"
        self.lesson.save(update_fields=("video_url",))

        response = self.client.get(self.lesson_url())

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, '<div class="lesson-video-block">')


class ArchiveNoticeTests(SharedWorldTestCase):
    """The archive notice follows what the page shows, not the enrollment alone.

    A reader whose enrollment is a GitHub archive cohort reads today's module
    like anyone else: the rail picks the newest current cohort's placement
    for them, and the notice used to call that page an older delivery
    (owner 2026-12-17).
    """

    def setUp(self) -> None:
        super().setUp()
        self.archive_cohort = Cohort.objects.create(
            course=self.course,
            slug="llm-zoomcamp-2024",
            title="LLM Zoomcamp 2024",
            description="archived",
            identifier="2024",
            year=2024,
            curriculum_format="legacy",
            delivery_mode=DeliveryMode.SELF_PACED,
            curriculum_source=CurriculumSource.GITHUB_ARCHIVE,
            archive_notice_path="cohorts/2024/README.md",
            archive_url=(
                "https://github.com/DataTalksClub/llm-zoomcamp/blob/"
                + ARCHIVE_SHA
                + "/cohorts/2024/README.md"
            ),
            archive_commit_sha=ARCHIVE_SHA,
        )
        user = get_user_model().objects.create_user(username="archive-alumnus")
        Enrollment.objects.create(student=user, course=self.archive_cohort)
        self.client.force_login(user)

    def test_a_current_placement_on_the_page_leaves_no_archive_notice(self) -> None:
        """The 2026 cohort places this module: the reader is on today's course."""

        for url in (self.module_url(), self.lesson_url()):
            with self.subTest(url=url):
                response = self.client.get(url)

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["delivery_cohort"], self.archive_cohort)
                # The homework the rail selects is the current cohort's, as for anyone.
                self.assertEqual(response.context["rail_cohort"], self.cohort_2026)
                self.assertEqual(response.context["rail_homework"], self.homework)
                self.assertIsNone(response.context["archive_cohort"])
                self.assertNotContains(response, 'id="delivery-heading"')
                self.assertNotContains(response, self.archive_cohort.archive_url)

    def test_without_a_current_placement_the_notice_keeps_the_archive_reachable(self) -> None:
        """No current cohort places this module: the reader's archive is the way on."""

        CohortSharedModule.objects.filter(cohort=self.cohort_2026).delete()
        details_url = reverse("cohort", args=[self.course.slug, self.archive_cohort.identifier])

        for url in (self.module_url(), self.lesson_url()):
            with self.subTest(url=url):
                response = self.client.get(url)
                body = response.content.decode()

                self.assertEqual(response.status_code, 200)
                self.assertIsNone(response.context["rail_cohort"])
                self.assertEqual(response.context["archive_cohort"], self.archive_cohort)
                self.assertContains(
                    response, '<h2 id="delivery-heading">2024 course materials</h2>'
                )
                # One link to the year's lessons and code, in a new tab.
                self.assertContains(
                    response,
                    (
                        f'href="{self.archive_cohort.archive_url}" target="_blank" '
                        'rel="noopener noreferrer">Lessons and code on GitHub</a>'
                    ),
                )
                self.assertEqual(body.count(self.archive_cohort.archive_url), 1)
                self.assertContains(response, f'href="{details_url}"')
                self.assertNotIn("older delivery", body.lower())
                self.assertNotIn("older curriculum", body.lower())


class ModulePageCourseRailTests(SharedWorldTestCase):
    """The module page: the one-module rail beside the module's syllabus."""

    def setUp(self) -> None:
        super().setUp()
        self.lesson_2 = SharedLesson.objects.create(
            module=self.module,
            position=1,
            slug="02-search",
            title="Search",
            summary="Index the FAQ and search it with keywords.",
            rendered_html="<h2>Search</h2>",
            **provenance("35555555-5555-4555-8555-555555555555", "01-agentic-rag/02-search.md"),
        )
        self.module_2 = SharedModule.objects.create(
            curriculum=self.shared,
            position=1,
            slug="02-vector-search",
            title="Vector Search",
            **provenance("23333333-3333-4333-8333-333333333333", "02-vector-search/module.yaml"),
        )
        SharedLesson.objects.create(
            module=self.module_2,
            position=0,
            slug="01-embeddings",
            title="Embeddings",
            **provenance("36666666-6666-4666-8666-666666666666", "02-vector-search/01.md"),
        )

    def sign_in(self, *read):
        from courses.models import SharedLessonReadState

        user = get_user_model().objects.create_user(username="rail-learner")
        Enrollment.objects.create(student=user, course=self.cohort_2026)
        for lesson in read:
            SharedLessonReadState.objects.create(user=user, shared_lesson=lesson)
        self.client.force_login(user)
        return user

    def lesson_path(self, lesson) -> str:
        return reverse("shared_lesson", args=[self.course.slug, lesson.module.slug, lesson.slug])

    def test_rail_is_this_module_only_with_its_neighbours(self) -> None:
        response = self.client.get(self.module_url())
        body = response.content.decode()

        self.assertContains(response, 'data-testid="course-rail"')
        self.assertContains(response, "Module contents")
        self.assertContains(response, "Module 1 · 2 lessons")
        rail = body[body.index('data-testid="course-rail"') :]
        # Back to the course, this module's lessons and homework, and the
        # next module as one arrow link: no other module's rows.
        self.assertIn(
            f'href="{reverse("course_family", args=[self.course.slug])}" '
            'data-testid="rail-course-link"',
            " ".join(rail.split()),
        )
        self.assertIn(self.lesson_path(self.lesson_2), rail)
        self.assertIn('data-testid="rail-homework"', rail)
        self.assertNotIn("Embeddings", rail)
        self.assertNotIn("course-rail-module", rail)
        self.assertIn('aria-label="Next module: Vector Search"', rail)
        self.assertNotIn("Previous module:", rail)
        self.assertIn('aria-current="page"', rail[: rail.index("Introduction")])

    def test_no_module_of_count_and_no_other_module_rows(self) -> None:
        response = self.client.get(self.module_url())

        self.assertNotContains(response, "Module 1 of")
        self.assertNotContains(response, "modules ·")

    def test_anonymous_visitor_gets_no_progress_and_starts_lesson_one(self) -> None:
        response = self.client.get(self.module_url())

        self.assertNotContains(response, 'data-testid="module-progress"')
        self.assertNotContains(response, 'read-indicator is-read"')
        self.assertNotContains(response, 'module-number is-read"')
        self.assertEqual(response.context["primary_action"]["label"], "Start lesson 1")
        self.assertEqual(response.context["primary_action"]["url"], self.lesson_path(self.lesson))
        self.assertContains(response, 'class="cta cta-primary', count=1)

    def test_open_registration_is_secondary_and_lesson_one_stays_primary(self) -> None:
        """Lessons need no account: the primary action opens lesson 1 even while
        registration is open, and registration is the secondary action."""

        from courses.models import RegistrationCampaign

        RegistrationCampaign.objects.create(
            slug="llm-2026", title="LLM Zoomcamp", current_course=self.cohort_2026
        )

        response = self.client.get(self.module_url())

        action = response.context["primary_action"]
        self.assertEqual(action["label"], "Start lesson 1")
        self.assertEqual(action["url"], self.lesson_path(self.lesson))
        registration = response.context["registration_action"]
        registration_url = reverse("registration_campaign", args=["llm-2026"])
        self.assertEqual(registration["url"], registration_url)
        self.assertContains(response, 'class="cta cta-primary', count=1)
        self.assertContains(response, 'class="cta cta-secondary')
        self.assertContains(response, f'href="{registration_url}"')
        self.assertNotContains(response, "Register to start lesson 1")

    def test_signed_in_learner_gets_no_registration_action(self) -> None:
        from courses.models import RegistrationCampaign

        RegistrationCampaign.objects.create(
            slug="llm-2026", title="LLM Zoomcamp", current_course=self.cohort_2026
        )
        self.sign_in()

        response = self.client.get(self.module_url())

        self.assertIsNone(response.context["registration_action"])

    def test_signed_in_learner_continues_with_the_first_unread_lesson(self) -> None:
        self.sign_in(self.lesson)

        response = self.client.get(self.module_url())

        self.assertEqual(response.context["primary_action"]["label"], "Continue with lesson 2")
        self.assertContains(response, 'data-testid="module-progress"')
        self.assertContains(response, "1 of 2 lessons done")
        self.assertContains(
            response, '<span class="read-indicator is-read" aria-hidden="true">✓</span>', html=False
        )

    def test_learner_who_read_every_lesson_goes_on_to_the_next_module(self) -> None:
        self.sign_in(self.lesson, self.lesson_2)

        response = self.client.get(self.module_url())

        action = response.context["primary_action"]
        self.assertEqual(action["label"], "Continue to module 2")
        self.assertTrue(
            action["url"].startswith(
                reverse("shared_module", args=[self.course.slug, self.module_2.slug])
            )
        )

    def test_syllabus_shows_lesson_descriptions_and_degrades_without_a_write_up(self) -> None:
        response = self.client.get(self.module_url())

        self.assertContains(response, "Index the FAQ and search it with keywords.")
        # Nothing imported for the write-up: those sections are not drawn.
        self.assertNotContains(response, 'data-testid="module-build"')
        self.assertNotContains(response, 'data-testid="module-extras"')
        self.assertContains(response, 'data-testid="module-homework"')

    def test_homework_is_one_row_on_the_module_page(self) -> None:
        """The steps open on the homework page itself; here it is title, status, date."""

        from courses.models import Question

        self.run_cohort()
        self.homework.state = "OP"
        self.homework.save(update_fields=["state"])
        Question.objects.create(homework=self.homework, text="First?", question_type="FF")
        self.sign_in()

        response = self.client.get(self.module_url())
        body = response.content.decode()

        row = body[body.index('data-testid="rail-homework"') :]
        row = row[: row.index("</li>")]
        self.assertIn(self.homework.title, row)
        self.assertIn("due", row)
        self.assertIn("status-pill", row)
        self.assertNotContains(response, 'data-testid="homework-rail-steps"')

    def test_a_long_module_lists_every_lesson(self) -> None:
        """One module on the rail leaves room for all of it: nothing is folded away."""

        extra = [
            SharedLesson.objects.create(
                module=self.module,
                position=index,
                slug=f"{index:02d}-extra",
                title=f"Extra lesson {index}",
                **provenance(
                    f"3777777{index % 10}-7777-4777-8777-77777777777{index // 10}",
                    f"01-agentic-rag/{index:02d}-extra.md",
                ),
            )
            for index in range(2, 16)
        ]
        response = self.client.get(self.module_url())
        body = response.content.decode()
        rail = body[body.index("data-rail-lessons") :]
        rail = rail[: rail.index("</ol>")]

        for lesson in (self.lesson, self.lesson_2, *extra):
            self.assertIn(f"/{lesson.slug}", rail)
        self.assertNotContains(response, "Show all")
        self.assertNotContains(response, "rail-unit-extra")
        self.assertNotContains(response, 'class="rail-more"')

    def test_anonymous_homework_row_has_no_steps(self) -> None:
        response = self.client.get(self.module_url())

        self.assertNotContains(response, 'data-testid="homework-rail-steps"')

    def test_self_paced_page_homework_row_is_content(self) -> None:
        """No cohort running: the row is the title, linking the module's own homework page."""

        self.end_cohort()
        user = self.sign_in()
        self.assertTrue(user.is_authenticated)
        response = self.client.get(self.module_url())
        body = response.content.decode()

        self.assertTrue(response.context["rail_self_paced"])
        self.assertIsNone(response.context["rail_homework_state"])
        row = body[body.index('data-testid="rail-homework"') :]
        row = row[: row.index("</li>")]
        self.assertIn("data-self-paced", row)
        self.assertIn(self.homework.title, row)
        self.assertIn(
            reverse("shared_module_homework", args=[self.course.slug, self.module.slug]), row
        )
        self.assertNotIn("status-pill", row)
        self.assertNotIn("rail-unit-due", row)
        self.assertNotIn("target=", row)
        self.assertNotContains(
            response, reverse("cohort_homework", args=[self.course.slug, "2026", "hw1"])
        )

    def test_lesson_page_carries_the_same_course_rail(self) -> None:
        response = self.client.get(self.lesson_url())
        body = response.content.decode()

        self.assertContains(response, 'data-testid="course-rail"')
        self.assertIn('data-testid="rail-course-link"', body)
        rail = body[body.index('data-testid="course-rail"') :]
        self.assertIn('aria-current="page"', rail)
