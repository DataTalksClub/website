"""A cohort lives only in the URL path; a ``?cohort=`` query is ignored.

One behavior for every course (courses/services/course_context.py): the
delivery context comes from enrollment alone -- never a query, the session or
a "Viewing as" switch -- cohort sub-pages are self-canonical, and a closed
shared-curriculum cohort is a legacy workspace
(``Cohort.legacy_workspace``).  Cohorts of other curriculum formats keep
their pages as they were.
"""

from __future__ import annotations

import re

from django.contrib.auth import get_user_model
from django.template import Context, Template
from django.urls import reverse

from courses.course_page_content import ProgramUnit, family_course_sections
from courses.models import Enrollment, Question
from courses.models.homework import QuestionTypes
from courses.services.course_context import resolve_delivery_context
from courses.tests.test_shared_course_routes import SharedWorldTestCase


class PathOnlyWorld(SharedWorldTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.session_key = f"course-context:{self.course.slug}"
        Question.objects.create(
            homework=self.homework,
            text="Pick one",
            question_type=QuestionTypes.MULTIPLE_CHOICE.value,
            possible_answers="A\nB",
            correct_answer="1",
        )

    def user(self, username: str, *cohorts):
        user = get_user_model().objects.create_user(username=username)
        for cohort in cohorts:
            Enrollment.objects.create(student=user, course=cohort)
        return user

    def homework_url(self) -> str:
        return reverse(
            "cohort_homework",
            kwargs={
                "course_slug": self.course.slug,
                "cohort_identifier": self.cohort_2026.identifier,
                "homework_slug": self.homework.slug,
            },
        )

    def cohort_url(self) -> str:
        return reverse(
            "cohort",
            kwargs={
                "course_slug": self.course.slug,
                "cohort_identifier": self.cohort_2026.identifier,
            },
        )

    def resolve(self, user=None):
        request = self.client.get(self.module_url()).wsgi_request
        if user is not None:
            request.user = user
        return resolve_delivery_context(request, self.course)


class PrecedenceTests(PathOnlyWorld):
    def test_sole_enrollment_is_the_context(self) -> None:
        user = self.user("solo", self.cohort_2026)
        context = self.resolve(user)

        self.assertEqual(context.source, "sole_enrollment")
        self.assertEqual(context.cohort, self.cohort_2026)

    def test_multi_enrolled_views_the_newest_own_cohort(self) -> None:
        user = self.user("multi-fresh", self.cohort_2026, self.cohort_self_paced)
        context = self.resolve(user)

        self.assertEqual(context.source, "newest_enrollment")
        self.assertEqual(context.cohort, self.cohort_self_paced)
        self.assertTrue(context.varies_response)

    def test_anonymous_reader_stays_cache_eligible(self) -> None:
        context = self.resolve()

        self.assertEqual(context.source, "none")
        self.assertFalse(context.varies_response)

    def test_cohort_path_visits_set_no_session_cohort(self) -> None:
        """A cohort is never remembered: the next cohort-free page ignores the visit."""

        user = self.user("visitor", self.cohort_2026, self.cohort_self_paced)
        self.client.force_login(user)

        self.client.get(self.homework_url())
        self.client.get(self.cohort_url())

        self.assertNotIn(self.session_key, self.client.session)
        response = self.client.get(self.module_url())
        self.assertEqual(response.context["delivery_cohort"], self.cohort_self_paced)

    def test_a_session_cohort_left_by_an_old_release_is_ignored(self) -> None:
        user = self.user("old-session", self.cohort_2026, self.cohort_self_paced)
        self.client.force_login(user)
        session = self.client.session
        session[self.session_key] = self.cohort_2026.identifier
        session.save()

        response = self.client.get(self.module_url())

        self.assertEqual(response.context["delivery_cohort"], self.cohort_self_paced)


class CohortQueryIgnoredTests(PathOnlyWorld):
    def test_module_query_renders_the_clean_page_and_remembers_nothing(self) -> None:
        response = self.client.get(self.module_url(), {"cohort": "2026"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, f'<link rel="canonical" href="https://datatalks.club{self.module_url()}">'
        )
        self.assertNotIn(self.session_key, self.client.session)
        self.assertNotIn("cohort=", response.content.decode())

    def test_lesson_query_renders_the_clean_page(self) -> None:
        response = self.client.get(self.lesson_url(), {"cohort": "1999"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, f'<link rel="canonical" href="https://datatalks.club{self.lesson_url()}">'
        )

    def test_query_never_overrides_the_learner_context(self) -> None:
        user = self.user("solo-query", self.cohort_2026)
        request = self.client.get(
            self.module_url(), {"cohort": self.cohort_self_paced.identifier}
        ).wsgi_request
        request.user = user

        context = resolve_delivery_context(request, self.course)

        self.assertEqual(context.cohort, self.cohort_2026)


class NoCohortQueryInPagesTests(PathOnlyWorld):
    def assert_no_cohort_query(self, url: str) -> None:
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, url)
        # The one project gallery (fde84ebb) filters by ?course=&cohort=; its
        # links are a filter, not a delivery-context query on a course page.
        gallery = reverse("all_projects")
        body = re.sub(rf'href="{re.escape(gallery)}\?[^"]*"', 'href=""', response.content.decode())
        self.assertNotIn("cohort=", body, url)

    def test_anonymous_pages(self) -> None:
        for url in (self.module_url(), self.lesson_url(), self.cohort_url(), self.homework_url()):
            self.assert_no_cohort_query(url)

    def test_enrolled_learner_pages(self) -> None:
        self.client.force_login(self.user("learner", self.cohort_2026))
        for url in (self.module_url(), self.lesson_url(), self.cohort_url(), self.homework_url()):
            self.assert_no_cohort_query(url)

    def test_multi_enrolled_lesson_and_neighbours_carry_no_cohort_query(self) -> None:
        self.client.force_login(self.user("neighbours", self.cohort_2026, self.cohort_self_paced))
        self.client.get(self.cohort_url())

        response = self.client.get(self.lesson_url())

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("cohort=", response.content.decode())
        for key in ("previous_lesson_url", "next_lesson_url", "module_url"):
            self.assertNotIn("cohort=", response.context[key])

    def test_homework_page_is_self_canonical(self) -> None:
        response = self.client.get(self.homework_url())

        self.assertContains(
            response, f'<link rel="canonical" href="https://datatalks.club{self.homework_url()}">'
        )


class NoCohortSwitchTests(PathOnlyWorld):
    """Owner 2026-12-10: the rail's "Viewing as" switch is removed."""

    def test_multi_enrolled_rail_offers_no_switch(self) -> None:
        self.client.force_login(self.user("switcher", self.cohort_2026, self.cohort_self_paced))

        response = self.client.get(self.module_url())

        self.assertNotContains(response, "Viewing as")
        self.assertNotContains(response, 'data-testid="rail-viewing-as"')
        self.assertNotContains(response, "<select")

    def test_the_switch_endpoint_is_gone(self) -> None:
        self.client.force_login(self.user("poster", self.cohort_2026, self.cohort_self_paced))

        response = self.client.post(
            f"/courses/{self.course.slug}/viewing-as",
            {"cohort": "2026", "next": self.module_url()},
        )

        self.assertIn(response.status_code, (404, 405))
        self.assertNotIn(self.session_key, self.client.session)


class LegacyWorkspaceTests(PathOnlyWorld):
    def test_open_cohort_homework_is_the_one_page_form(self) -> None:
        self.client.force_login(self.user("current", self.cohort_2026))

        response = self.client.get(self.homework_url())

        self.assertTemplateNotUsed(response, "homework/steps.html")
        self.assertTemplateUsed(response, "homework/homework.html")

    def test_closed_cohort_homework_is_the_classic_form_without_the_rail(self) -> None:
        self.cohort_2026.finished = True
        self.cohort_2026.save()
        self.client.force_login(self.user("alumnus", self.cohort_2026))

        response = self.client.get(self.homework_url())

        self.assertEqual(response.status_code, 200)
        self.assertTemplateNotUsed(response, "homework/steps.html")
        self.assertTemplateUsed(response, "homework/homework.html")
        self.assertNotContains(response, 'data-testid="course-rail"')
        self.assertContains(response, "Lessons: current edition")
        self.assertContains(response, f'href="{self.module_url()}"')

    def test_closed_cohort_of_another_format_keeps_its_pages(self) -> None:
        self.cohort_2026.finished = True
        self.cohort_2026.curriculum_format = "legacy"
        self.cohort_2026.save()
        self.client.force_login(self.user("legacy-format", self.cohort_2026))

        response = self.client.get(self.homework_url())

        self.assertTemplateUsed(response, "homework/homework.html")

    def test_closed_cohort_step_url_lands_on_the_homework_page(self) -> None:
        self.cohort_2026.finished = True
        self.cohort_2026.save()
        self.client.force_login(self.user("bookmark", self.cohort_2026))

        response = self.client.get(f"{self.homework_url()}/intro")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], self.homework_url())


class SitemapAndFamilyTests(PathOnlyWorld):
    def test_course_sitemap_entries_carry_the_curriculum_lastmod(self) -> None:
        response = self.client.get("/sitemaps/courses.xml")
        body = response.content.decode()
        lastmod = self.shared.updated_at.date().isoformat()

        self.assertIn(
            f"<loc>https://datatalks.club{self.module_url()}</loc><lastmod>{lastmod}</lastmod>",
            body,
        )
        self.assertIn(
            f"<loc>https://datatalks.club/courses/{self.course.slug}</loc>"
            f"<lastmod>{lastmod}</lastmod>",
            body,
        )

    def test_family_program_links_every_module(self) -> None:
        # The merged "Program and schedule" list links every module to its
        # cohort-free public page, for every family.
        built = family_course_sections(
            modules=(
                ProgramUnit("Intro", url="/courses/x/01-intro"),
                ProgramUnit("Regression", url="/courses/x/02-regression"),
            )
        )
        template = Template(
            '{% include "courses/_course_sections.html" with marketing=marketing %}'
        )

        html = template.render(Context({"marketing": built}))

        self.assertIn('<a href="/courses/x/01-intro">Intro</a>', html)
        self.assertIn('<a href="/courses/x/02-regression">Regression</a>', html)
