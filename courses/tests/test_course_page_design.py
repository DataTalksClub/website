"""Contracts for the design system course page (issue #179, mockup 6b).

The hero is the course family landing's -- the title, the course's written
promise and one primary action -- and the
cohort's workspace opens under it with its own navigation row and the Homework
and Projects tables whose deadlines and states are all readable at once.
Mockup 6b's centred hero and single module accordion are not part of that
contract; its colours, pills, mono labels and panels are.
"""

import re
from pathlib import Path
from datetime import UTC, date

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase
from django.urls import reverse

from accounts.studio_test_support import grant_studio_role

from courses.course_page_content import (
    course_modules,
    submission_progress,
)
from courses.models import (
    Cohort,
    CourseRegistration,
    HomeworkState,
    ProjectState,
    RegistrationCampaign,
    SharedCurriculum,
    SharedModule,
)
from courses.tests.course_view_base import CourseDetailViewTestBase, credentials
from courses.views.course_page_context import listed_modules
from courses.views.course_primary_action import cohort_primary_action
from test_support.css_rules import foreign_stylesheets, links_the_design_system

DESIGN_SYSTEM_CSS = Path(__file__).resolve().parents[2] / "core/static/core/css/design-system.css"
COURSE_TEMPLATE = Path(__file__).resolve().parents[1] / "templates" / "courses" / "course.html"


class CoursePageSectionSourceTests(SimpleTestCase):
    """The cohort page draws Homework first and a second Projects section.

    Pure source read, so the fast owner-behaviour gate can run it without a
    test DB: a rollback that drops either list must fail before reaching main.
    """

    def test_homework_comes_first_and_projects_come_second(self) -> None:
        source = COURSE_TEMPLATE.read_text(encoding="utf-8")
        homework = source.index('id="homework-heading">Homework</h2>')
        projects = source.index('id="projects-heading">Projects</h2>')
        self.assertLess(homework, projects)

    def test_both_sections_share_the_syllabus_timeline(self) -> None:
        source = COURSE_TEMPLATE.read_text(encoding="utf-8")
        self.assertIn("courses/_syllabus_timeline.html", source)
        self.assertIn("cohort_homework_steps", source)
        self.assertIn("cohort_project_steps", source)


class CoursePageEditorialContentTests(CourseDetailViewTestBase):
    def test_modules_number_homework_then_projects_continuously(self):
        modules = course_modules(["a", "b"], ["c"])

        self.assertEqual([module.number for module in modules], ["01", "02", "03"])
        self.assertEqual([module.kind for module in modules], ["homework", "homework", "project"])

    def test_progress_counts_only_the_modules_this_learner_submitted(self):
        class Item:
            def __init__(self, submitted):
                self.submitted = submitted

        modules = course_modules([Item(True), Item(False)], [Item(True), Item(False)])

        progress = submission_progress(modules)

        self.assertEqual(progress.submitted, 2)
        self.assertEqual(progress.total, 4)
        self.assertEqual(progress.percent, 50)

    def test_progress_is_absent_when_the_course_has_no_modules(self):
        self.assertIsNone(submission_progress(()))


class ListedModulesTests(CourseDetailViewTestBase):
    """The progress bar counts exactly the rows the page lists."""

    def test_a_module_cohort_counts_only_its_flow(self):
        class Entry:
            def __init__(self, kind, item):
                self.kind = kind
                self.homework = item if kind == "module" else None
                self.project = item if kind == "project" else None

        homeworks = list(self.homeworks)
        modules = course_modules(homeworks, [])
        flow = [Entry("module", homeworks[0]), Entry("module", homeworks[1])]

        listed = listed_modules(modules, True, flow)

        self.assertEqual([module.item for module in listed], homeworks[:2])
        self.assertEqual(submission_progress(listed).total, 2)
        # A table cohort lists, and counts, every row.
        self.assertEqual(listed_modules(modules, False, ()), modules)


class CoursePageRenderTests(CourseDetailViewTestBase):
    def test_course_page_does_not_render_backend_promise_copy(self):
        body = self.client.get(self.course_url()).content.decode()

        self.assertNotIn("you'll ship:", body)

    def test_course_page_does_not_render_a_cohort_identifier_eyebrow(self):
        body = self.client.get(self.course_url()).content.decode()
        hero_match = re.search(r"<section[^>]*\bcourse-hero\b[^>]*>", body)
        self.assertIsNotNone(hero_match)
        assert hero_match is not None
        hero_start = hero_match.start()
        hero = body[hero_start : body.index("</section>", hero_start)]

        self.assertNotIn("mono-label-indigo", hero)

    def test_course_page_carries_its_own_stylesheet_and_loads_no_legacy_css(self):
        """Design system (issue #179) replaced the adopted shell with one inline stylesheet."""

        body = self.client.get(self.course_url()).content.decode()

        self.assertIn("<style>", body)
        for retired in (
            "/static/courses.css",
            "/static/core/site_shell.css",
            "/static/core/accessibility.css",
            "tailwindcss",
            "fontawesome",
        ):
            with self.subTest(asset=retired):
                self.assertNotIn(retired, body)
        self.assertEqual(foreign_stylesheets(body), [])
        self.assertTrue(links_the_design_system(body))

    def test_course_page_leaks_no_unrendered_template_syntax(self):
        body = self.client.get(self.course_url()).content.decode()

        for leak in ("{#", "#}", "{%", "%}", "{{", "}}"):
            with self.subTest(token=leak):
                self.assertNotIn(leak, body)

    def test_homework_and_projects_are_two_lists_of_open_rows(self):
        """Homework and projects are separate sections using the shared timeline.

        Every deadline and state is on the page at once instead of behind a
        disclosure, and both sections share the course landing's numbered-steps
        schedule component (courses/_syllabus_timeline.html).
        """

        response = self.client.get(self.course_url())
        body = response.content.decode()
        page = body[body.index("<main") : body.index("</main>")]

        homework_count = len(response.context["homeworks"])
        project_count = len(response.context["projects"])
        self.assertContains(response, 'id="homework-heading"')
        self.assertContains(response, 'id="projects-heading"')
        self.assertEqual(
            len(re.findall(r'<ol class="steps steps-schedule" role="list">', page)),
            2,
        )
        self.assertNotIn("course-rows-head", page)
        self.assertEqual(
            len(re.findall(r'<li class="steps-item steps-(?:homework|project)\b', page)),
            homework_count + project_count,
        )
        # Guests do not see personal status pills or "Not submitted" / "Already scored".
        self.assertNotContains(response, 'class="status-pill')
        self.assertNotContains(response, "Already scored")
        self.assertNotContains(response, "Not submitted")
        # Nothing on the page has to be opened to read a deadline or a state.
        self.assertNotIn("<details", page)

    def test_a_closed_row_shows_its_date_without_a_countdown(self):
        """"Closed" beside "2 days left" contradicts itself (owner audit 2026-12-06)."""
        self.homework3.state = HomeworkState.CLOSED.value
        self.homework3.save(update_fields=["state"])
        self.client.login(**credentials)

        body = self.client.get(self.course_url()).content.decode()

        self.assertNotIn(f'data-deadline="{self.homework3.due_date.isoformat()}"', body)
        # The open row keeps its countdown, as on the old platform.
        self.assertIn(f'data-deadline="{self.homework2.due_date.isoformat()}"', body)

    def test_assignment_rows_use_the_shared_schedule_timeline(self):
        """Cohort assignment rows reuse the shared steps-schedule component."""

        body = self.client.get(self.course_url()).content.decode()
        self.assertIn('class="steps-frame"', body)
        self.assertIn('class="steps steps-schedule"', body)
        self.assertNotIn("course-rows", body)
        self.assertNotIn("course-flow-module", body)

    def test_header_has_one_primary_action_and_cohort_tabs(self):
        self.import_materials()

        response = self.client.get(self.course_url())
        body = response.content.decode()
        actions_start = body.index('class="course-actions"')
        actions_end = body.index("</div>", actions_start)
        actions_block = body[actions_start:actions_end]

        # One CTA button in the header actions; workspace links live in tabs.
        # The page itself needs no pill, and the materials ride the primary
        # action: the row keeps the leaderboard, the dashboard and the
        # submissions (owner, 2026-12-11).
        self.assertEqual(actions_block.count('class="cta'), 1)
        self.assertContains(response, 'class="cohort-tabs"')
        self.assertNotContains(response, ">Overview</a>")
        self.assertContains(response, "Course leaderboard")
        self.assertContains(response, "Course dashboard")
        self.assertContains(response, "Project submissions")
        # The row wears the design system's own filter pill, one per destination,
        # rather than a pill of this page's own.
        self.assertContains(response, 'class="filter-pill interactive-lift"', count=3)
        self.assertNotContains(response, 'cohort-tab"')

    def test_a_course_row_carries_its_deadline_under_its_title(self):
        homework = self.homeworks[-1]

        # Signed-in learners see deadline + personal status pill; guests see
        # deadline only without personal status pills.
        self.client.login(**credentials)
        response = self.client.get(self.course_url())
        body = response.content.decode()

        row = re.search(
            rf'<li class="steps-item[^"]*">(?:(?!</li>).)*?{re.escape(homework.title)}.*?</li>',
            body,
            re.DOTALL,
        )
        self.assertIsNotNone(row)
        assert row is not None
        row_html = row.group(0)
        self.assertIn('class="steps-when', row_html)
        self.assertIn('class="time-left"', row_html)
        self.assertIn('<span class="sr-only">Deadline:</span>', row_html)
        self.assertIn('class="status-pill', row_html)

    def test_compact_rows_write_the_deadline_in_the_schedule_voice(self):
        """The deadline reads "Mon 8 Nov 2021, 00:59", as the site's schedules do."""

        response = self.client.get(self.course_url())
        body = response.content.decode()
        homework = self.homeworks[-1]
        deadline = homework.due_date.astimezone(UTC).strftime("%a %-d %b %Y, %H:%M")

        row = re.search(
            rf'<li class="steps-item[^"]*">(?:(?!</li>).)*?{re.escape(homework.title)}.*?</li>',
            body,
            re.DOTALL,
        )
        self.assertIsNotNone(row)
        assert row is not None
        when = re.search(r'<p class="steps-when[^"]*">(.*?)</p>', row.group(0), re.DOTALL)
        self.assertIsNotNone(when)
        assert when is not None
        self.assertIn(deadline, when.group(1))
        self.assertNotIn("(", when.group(1))

    def test_other_editions_are_one_row_of_year_pills_marking_this_one(self):
        """Editions read as year pills, not full-width rows repeating the title."""

        self.course.visible = True
        self.course.year = 2021
        self.course.save(update_fields=["visible", "year"])
        newer = Cohort.objects.create(
            course=self.course.course,
            title="Test Course 2026",
            slug="test-course-2026",
            identifier="edition-2026",
            year=2026,
            visible=True,
        )

        body = self.client.get(self.course_url()).content.decode()
        start = body.index('id="other-editions-heading"')
        editions = body[start : body.index("</section>", start)]

        self.assertIn('<ul class="filter-pills course-editions" role="list"', editions)
        pills = re.findall(
            r'<a\s+class="filter-pill interactive-lift"(.*?)>(.*?)</a>', editions, re.DOTALL
        )
        self.assertEqual([label for _, label in pills], [newer.identifier, self.course.identifier])
        current = [attrs for attrs, label in pills if label == self.course.identifier][0]
        self.assertIn('aria-current="page"', current)
        newer_attrs = [attrs for attrs, label in pills if label == newer.identifier][0]
        self.assertNotIn("aria-current", newer_attrs)
        # The family title is not repeated as visible row text beside each year.
        self.assertNotIn(">Test Course 2026<", editions)
        self.assertNotIn("list-row", editions)

    def test_every_band_holds_the_shared_reading_column(self):
        """The course page holds the column the rest of the site holds."""

        body = self.client.get(self.course_url()).content.decode()
        page = body[body.index("<main") : body.index("</main>")]

        shells = re.findall(r'class="(shell[^"]*)"', page)
        self.assertTrue(shells)
        for shell in shells:
            with self.subTest(shell=shell):
                self.assertIn("content-shell", shell)

    def test_the_course_profile_is_an_action_beside_the_others(self):
        """Workspace navigation is one row that opens the cohort's workspace."""

        self.import_materials()
        self.client.login(**credentials)

        body = self.client.get(self.course_url()).content.decode()

        profile_url = reverse(
            "cohort_enrollment",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
            },
        )
        # The hero ends on the learner's own line; the navigation row follows
        # it, above the modules it leads into.
        self.assertLess(
            body.index('class="course-actions"'), body.index("Your work in this course")
        )
        self.assertLess(body.index("Your work in this course"), body.index('class="cohort-tabs"'))
        self.assertLess(body.index('class="cohort-tabs"'), body.index(profile_url))
        self.assertLess(
            body.index('class="cohort-tabs"'), body.index('id="curriculum-flow-heading"')
        )

    def test_cohort_header_has_single_primary_action_and_workspace_tabs(self):
        """Course header carries at most one primary button; LMS links live in tabs."""

        self.import_materials()
        body = self.client.get(self.course_url()).content.decode()

        actions_match = re.search(
            r'<div class="course-actions">(.*?)</div>',
            body,
            re.DOTALL,
        )
        self.assertIsNotNone(actions_match)
        assert actions_match is not None
        actions_html = actions_match.group(1)
        self.assertLessEqual(len(re.findall(r'class="[^"]*\bcta\b', actions_html)), 1)
        self.assertNotIn("Course leaderboard", actions_html)
        self.assertNotIn("Course dashboard", actions_html)
        self.assertNotIn("Project submissions", actions_html)

        tabs_match = re.search(
            r'<nav class="cohort-tabs" aria-label="Cohort navigation">(.*?)</nav>',
            body,
            re.DOTALL,
        )
        self.assertIsNotNone(tabs_match)
        assert tabs_match is not None
        tabs_html = tabs_match.group(1)
        for label in ("Course leaderboard", "Course dashboard", "Project submissions"):
            self.assertIn(label, tabs_html)
        # The page itself and the materials stay out of the row (owner,
        # 2026-12-11): no self-link, and the hero already opens the materials.
        self.assertNotIn("Overview", tabs_html)
        self.assertNotIn("Course materials", tabs_html)

    def test_a_signed_out_visitor_sees_no_learner_panel(self):
        response = self.client.get(self.course_url())

        self.assertNotContains(response, "Your work in this course")
        self.assertIsNone(response.context["submission_progress"])
        # The shared stylesheet documents the progressbar role in a comment, so the
        # absence of the bar is asserted against the element the page would draw.
        self.assertNotContains(response, 'class="progress-fill"')

    def test_an_enrolled_learner_sees_a_progress_bar_backed_by_real_submissions(self):
        self.client.login(**credentials)

        response = self.client.get(self.course_url())

        progress = response.context["submission_progress"]
        submitted = sum(1 for homework in response.context["homeworks"] if homework.submitted)
        submitted += sum(1 for project in response.context["projects"] if project.submitted)
        self.assertEqual(progress.submitted, submitted)
        self.assertContains(response, "Your work in this course")
        self.assertContains(response, 'class="progress-fill"')
        self.assertContains(
            response,
            f'aria-valuenow="{progress.submitted}"',
        )
        self.assertContains(
            response,
            f"{progress.submitted} of {progress.total} modules submitted",
        )

    def test_a_module_keeps_its_deadline_status_and_the_page_it_links_to(self):
        homework = self.homeworks[0]

        guest_response = self.client.get(self.course_url())
        self.assertContains(guest_response, homework.title)
        self.assertNotContains(guest_response, 'class="status-pill')

        self.client.login(**credentials)
        response = self.client.get(self.course_url())

        self.assertContains(response, homework.title)
        if homework.state != HomeworkState.CLOSED.value:
            self.assertContains(
                response,
                reverse(
                    "cohort_homework",
                    kwargs={
                        "course_slug": self.course.course.slug,
                        "cohort_identifier": self.course.identifier,
                        "homework_slug": homework.slug,
                    },
                ),
            )
        self.assertContains(response, 'class="status-pill')

    def test_a_project_module_keeps_its_state_specific_destination(self):
        self.completed_project.state = ProjectState.COLLECTING_SUBMISSIONS.value
        self.completed_project.save()

        response = self.client.get(self.course_url())

        self.assertContains(
            response,
            reverse(
                "cohort_project",
                kwargs={
                    "course_slug": self.course.course.slug,
                    "cohort_identifier": self.course.identifier,
                    "project_slug": self.completed_project.slug,
                },
            ),
        )

    def test_the_faq_panel_appears_only_for_a_course_that_has_one(self):
        response = self.client.get(self.course_url())
        self.assertNotContains(response, "Questions before you start?")

        # The FAQ link is a family-level, database-owned fact -- not a per-cohort
        # field -- so every edition of a family with one shows the same link.
        self.course.course.faq_document_url = "https://example.invalid/course-faq"
        self.course.course.save(update_fields=["faq_document_url"])

        response = self.client.get(self.course_url())

        self.assertContains(response, "Questions before you start?")
        self.assertContains(response, 'href="https://example.invalid/course-faq"')

    def test_an_archived_edition_shows_the_same_family_faq_link(self):
        """The FAQ link is a family fact, so every edition shows the same one.

        There is no per-cohort override any more (``Cohort.faq_document_url`` is
        gone): a finished, archived edition of the family renders the identical
        link a current edition does, rather than some frozen edition-specific
        value.
        """

        self.course.course.faq_document_url = "https://example.invalid/course-faq"
        self.course.course.save(update_fields=["faq_document_url"])
        archived_cohort = Cohort.objects.create(
            course=self.course.course,
            title="Test Course 2022",
            slug="test-course-2022",
            year=2022,
            finished=True,
        )

        response = self.client.get(
            reverse(
                "cohort",
                kwargs={
                    "course_slug": self.course.course.slug,
                    "cohort_identifier": archived_cohort.identifier,
                },
            )
        )

        self.assertContains(response, "Questions before you start?")
        self.assertContains(response, 'href="https://example.invalid/course-faq"')

    def test_no_dateline_row_sits_under_the_title(self):
        """Owner, 2026-12-05: the "Live cohort / Registered" row was not needed."""
        self.course.start_date = date(2027, 1, 18)
        self.course.save(update_fields=["start_date"])

        response = self.client.get(self.course_url())

        self.assertNotContains(response, 'class="course-when"')
        self.assertNotIn("course_facts", response.context)

    def test_the_registration_count_sits_beside_the_register_action(self):
        campaign = RegistrationCampaign.objects.create(
            slug="test-course", title="Test Course", current_course=self.course
        )
        for email in ("a@example.com", "b@example.com"):
            CourseRegistration.objects.create(campaign=campaign, course=self.course, email=email)

        response = self.client.get(self.course_url())

        actions = re.search(
            r'<div class="course-actions">(.*?)</div>', response.content.decode(), re.DOTALL
        )
        assert actions is not None
        self.assertIn("Register for the cohort", actions.group(1))
        self.assertIn('<p class="course-registered">2 people registered</p>', actions.group(1))

    def test_no_registration_count_line_without_registrations(self):
        response = self.client.get(self.course_url())

        self.assertNotContains(response, 'class="course-registered"')

    def test_past_cohort_shows_how_many_people_signed_up(self):
        campaign = RegistrationCampaign.objects.create(
            slug="past-cohort-campaign", title="Past Cohort", current_course=None
        )
        CourseRegistration.objects.create(
            campaign=campaign, course=self.course, email="one@example.com"
        )
        CourseRegistration.objects.create(
            campaign=campaign, course=self.course, email="two@example.com"
        )
        self.course.finished = True
        self.course.save(update_fields=["finished"])

        response = self.client.get(self.course_url())

        self.assertContains(response, "2 people signed up")

    def test_the_lede_is_the_written_promise_never_a_derived_description(self):
        """The importer fills a required field with a placeholder; it is not copy."""
        self.course.course.outcome = "Build production-grade data pipelines."
        self.course.course.save(update_fields=["outcome"])
        self.course.description = (
            f"The {self.course.identifier} live delivery of {self.course.course.title}."
        )

        response = self.client.get(self.course_url())

        self.assertContains(response, "Build production-grade data pipelines.")
        self.assertNotContains(response, "live delivery")

    def test_the_lede_is_the_course_promise_not_a_schedule_description(self):
        """An authored cohort description can be the edition's schedule.

        Owner, 2026-12-06: dates do not belong in the lede; the course's
        written outcome is the promise.
        """
        self.course.course.outcome = "Build, scale and monitor production agents."
        self.course.course.save(update_fields=["outcome"])
        self.course.description = (
            "A free course. Pre-Course Live Q&A: 10 Nov 2026; starts Mon 16 Nov; "
            "teaching ends Sun 20 Dec."
        )
        self.course.save(update_fields=["description"])

        body = self.client.get(self.course_url()).content.decode()
        lede = re.search(r'<div class="course-lede">(.*?)</div>', body, re.DOTALL)

        assert lede is not None
        self.assertIn("Build, scale and monitor production agents.", lede.group(1))
        self.assertNotIn("starts Mon 16 Nov", body)

    def test_an_enrolled_learner_continues_on_the_current_homework(self):
        """Materials in a repository: the homework open for them is the action."""
        self.course.github_repo_url = "https://github.com/DataTalksClub/test-course"
        self.course.save(update_fields=["github_repo_url"])
        self.client.login(**credentials)

        body = self.client.get(self.course_url()).content.decode()
        actions_start = body.index('class="course-actions"')
        actions = body[actions_start : body.index("</div>", actions_start)]

        homework_url = reverse(
            "cohort_homework",
            args=[self.course.course.slug, self.course.identifier, self.homework3.slug],
        )
        self.assertIn(f'href="{homework_url}"', actions)
        self.assertIn("Open current homework", actions)
        self.assertNotIn("Open the course on GitHub", actions)
        # The repository is not a workspace link: the row keeps the
        # leaderboard, the dashboard and the submissions, never a materials
        # pill beside the action (owner, 2026-12-11).
        self.assertNotIn("Course materials", body)

    def test_the_registration_count_is_not_shown_beside_a_learner_action(self):
        campaign = RegistrationCampaign.objects.create(
            slug="test-course", title="Test Course", current_course=self.course
        )
        CourseRegistration.objects.create(
            campaign=campaign, course=self.course, email="a@example.com"
        )
        self.course.github_repo_url = "https://github.com/DataTalksClub/test-course"
        self.course.save(update_fields=["github_repo_url"])
        self.client.login(**credentials)

        response = self.client.get(self.course_url())

        self.assertNotContains(response, 'class="course-registered"')

    def test_the_learner_block_never_names_registered_or_enrolled(self):
        """Owner, 2026-12-06: registered vs enrolled is internal."""
        self.client.login(**credentials)
        body = self.client.get(self.course_url()).content.decode()
        start = body.index('<div class="course-learner">')
        block = body[start : body.index("</section>", start)]

        self.assertIn("Your work in this course", block)
        self.assertNotIn("status-pill", block)
        self.assertNotIn("enrolled", block.lower())

    def test_studio_is_an_operator_corner_pill_never_a_learner_link(self):
        studio_url = reverse("studio_courses_course", args=[self.course.slug])
        self.client.login(**credentials)
        learner = self.client.get(self.course_url()).content.decode()
        self.assertNotIn("data-studio-corner-link", learner)
        self.assertNotIn(studio_url, learner)

        operator = get_user_model().objects.create_user(
            username="operator", email="operator@example.test", password="pw-12345", is_staff=True
        )
        grant_studio_role(operator, "course_operator")
        self.client.force_login(operator)
        body = self.client.get(self.course_url()).content.decode()

        self.assertIn(
            f'<a class="studio-corner-link interactive-lift" href="{studio_url}" '
            "data-studio-corner-link>",
            body,
        )
        self.assertIn("<span>Open in Studio</span>", body)
        self.assertNotIn("Manage course in Studio", body)
        # Not enrolled, so no empty "Your work" heading either.
        self.assertNotIn("Your work in this course", body)
        # The pill opens the header band, ahead of the hero's heading.
        self.assertLess(body.index("data-studio-corner-link"), body.index('<h1 id="course-heading">'))

    def test_the_navigation_never_repeats_the_primary_action(self):
        """No link on the page says the same thing twice."""
        module = self.import_materials()
        module_url = f'href="/courses/{self.course.course.slug}/{module.slug}"'

        body = self.client.get(self.course_url()).content.decode()

        self.assertEqual(body.count(module_url), 1)
        self.assertEqual(body.count("Course materials"), 0)

    def test_the_navigation_leaves_the_materials_out_when_registration_leads(self):
        """Registration is the primary action: the workspace row keeps the
        leaderboard, the dashboard and the submissions, never a second way
        into the materials (owner, 2026-12-11)."""
        module = self.import_materials()
        RegistrationCampaign.objects.create(
            slug="test-course", title="Test Course", current_course=self.course
        )

        body = self.client.get(self.course_url()).content.decode()

        # Registration is the primary action; the materials stay out of the row.
        self.assertIn("Register for the cohort", body)
        tabs_match = re.search(
            r'<nav class="cohort-tabs" aria-label="Cohort navigation">(.*?)</nav>',
            body,
            re.DOTALL,
        )
        self.assertIsNotNone(tabs_match)
        assert tabs_match is not None
        tabs_html = tabs_match.group(1)
        for label in ("Course leaderboard", "Course dashboard", "Project submissions"):
            self.assertIn(label, tabs_html)
        self.assertNotIn("Course materials", tabs_html)
        self.assertEqual(
            body.count(f'href="/courses/{self.course.course.slug}/{module.slug}"'),
            0,
        )

    def test_an_enrolled_learner_opens_the_course_materials_under_their_own_name(self):
        self.import_materials()
        # The base fixture already enrols the signed-in learner in this cohort.
        self.client.login(**credentials)

        response = self.client.get(self.course_url())

        self.assertContains(response, "Course materials")
        self.assertNotContains(response, "Start module 1")

    def test_a_cohort_with_nothing_to_open_draws_no_button(self):
        """No registration and no materials is no destination, not an empty action row."""

        response = self.client.get(self.course_url())

        self.assertIsNone(response.context["primary_action"])
        self.assertNotContains(response, 'class="course-actions"')
        self.assertContains(response, 'class="cohort-tabs"')

    def homeworks_queryset_cleanup(self):
        self.course.homework_set.all().delete()
        self.course.project_set.all().delete()
        self.course.start_date = None
        self.course.end_date = None
        self.course.save()

    def import_materials(self):
        """Give the cohort a repository and one module on the platform; return the module."""

        self.course.github_repo_url = "https://github.com/DataTalksClub/test-course"
        self.course.curriculum_format = Cohort.CurriculumFormat.SHARED
        self.course.save()
        curriculum = SharedCurriculum.objects.create(course=self.course.course)
        return SharedModule.objects.create(
            curriculum=curriculum, position=0, slug="module-one", title="Module One"
        )


class CohortPrimaryActionTests(CourseDetailViewTestBase):
    """One decision for the hero button and the workspace navigation."""

    def action(self, **overrides):
        arguments = {
            "registration_wall_blocked": False,
            "registration_campaign": None,
            "next_edition_campaign": None,
            "has_enrollment": False,
            "has_registration": False,
            "materials_url": "/courses/test-course/module-one",
            "materials_on_platform": True,
        }
        return cohort_primary_action(**{**arguments, **overrides})

    def test_a_visitor_whom_no_registration_is_offered_starts_the_first_module(self):
        action = self.action()

        self.assertEqual(
            (action.kind, action.label, action.href),
            (
                "materials",
                "Start module 1",
                "/courses/test-course/module-one",
            ),
        )

    def test_an_enrolled_or_registered_learner_opens_the_materials(self):
        for state in ({"has_enrollment": True}, {"has_registration": True}):
            with self.subTest(state):
                self.assertEqual(self.action(**state).label, "Course materials")

    def test_a_campaign_promoting_this_edition_is_the_action(self):
        campaign = RegistrationCampaign.objects.create(slug="test-course", title="Test Course")

        action = self.action(registration_campaign=campaign)

        self.assertEqual((action.kind, action.label), ("register", "Register for the cohort"))
        self.assertEqual(action.href, reverse("registration_campaign", args=[campaign.slug]))

    def test_the_next_edition_is_offered_only_when_this_one_is_closed(self):
        campaign = RegistrationCampaign.objects.create(slug="next", title="Next")

        action = self.action(next_edition_campaign=campaign)

        self.assertEqual(
            (action.kind, action.label), ("next_edition", "Register for the next edition")
        )
        # An enrolled learner stays on this cohort's materials.
        self.assertEqual(
            self.action(next_edition_campaign=campaign, has_enrollment=True).kind, "materials"
        )

    def test_an_approval_gate_comes_before_anything_else(self):
        campaign = RegistrationCampaign.objects.create(slug="test-course", title="Test Course")

        action = self.action(registration_wall_blocked=True, registration_campaign=campaign)

        self.assertEqual((action.kind, action.href), ("approval", ""))

    def test_a_family_without_imported_materials_opens_its_repository(self):
        action = self.action(
            materials_url="https://github.com/DataTalksClub/test-course",
            materials_on_platform=False,
        )

        self.assertEqual((action.kind, action.label), ("repository", "Open the course on GitHub"))
        self.assertEqual(action.target, "_blank")

    def test_a_learner_with_repository_materials_opens_the_current_homework(self):
        for state in ({"has_enrollment": True}, {"has_registration": True}):
            with self.subTest(state):
                action = self.action(
                    **state,
                    materials_url="https://github.com/DataTalksClub/test-course",
                    materials_on_platform=False,
                    current_homework_url="/courses/test-course/2026/homework/hw1",
                )
                self.assertEqual(
                    (action.kind, action.label, action.href, action.target),
                    ("homework", "Open current homework", "/courses/test-course/2026/homework/hw1", ""),
                )

    def test_a_visitor_never_gets_the_homework_action(self):
        action = self.action(
            materials_url="https://github.com/DataTalksClub/test-course",
            materials_on_platform=False,
            current_homework_url="/courses/test-course/2026/homework/hw1",
        )

        self.assertEqual(action.kind, "repository")

    def test_platform_materials_stay_ahead_of_the_homework(self):
        action = self.action(has_enrollment=True, current_homework_url="/hw")

        self.assertEqual(action.kind, "materials")

    def test_a_cohort_with_no_materials_at_all_offers_nothing(self):
        self.assertIsNone(self.action(materials_url="", materials_on_platform=False))


class CoursePageBreadcrumbTests(CourseDetailViewTestBase):
    """The trail the adopted shell drew, restored as the design system primitive."""

    def breadcrumb_nav(self):
        body = self.client.get(self.course_url()).content.decode()
        trails = re.findall(
            r'<nav class="[^"]*\bbreadcrumbs\b[^"]*" aria-label="Breadcrumb">(.*?)</nav>',
            body,
            re.DOTALL,
        )
        self.assertEqual(len(trails), 1)
        return body, trails[0]

    def test_the_trail_is_an_ordered_list_from_the_hub_to_this_cohort(self):
        _body, trail = self.breadcrumb_nav()

        self.assertIn("<ol>", trail)
        self.assertNotIn("<ul>", trail)
        crumbs = re.findall(r"<li[^>]*>(.*?)</li>", trail, re.DOTALL)
        self.assertEqual(len(crumbs), 2)
        self.assertIn(f'href="{reverse("course_list")}"', crumbs[0])
        self.assertIn(">Courses<", crumbs[0])
        self.assertIn(f">{self.course.title}<", crumbs[1])

    def test_the_trail_stops_at_the_family_and_the_h1_names_the_cohort(self):
        """A last crumb repeating the heading is the same words twice."""

        body, trail = self.breadcrumb_nav()

        self.assertNotIn("aria-current", trail)
        self.assertIn(f'<h1 id="course-heading">{self.course.title}</h1>', body)

    def test_every_crumb_is_a_link(self):
        _body, trail = self.breadcrumb_nav()

        crumbs = re.findall(r"<li[^>]*>(.*?)</li>", trail, re.DOTALL)
        self.assertTrue(crumbs)
        for crumb in crumbs:
            self.assertIn("<a", crumb)

    def test_separators_are_css_drawn_and_never_written_into_the_markup(self):
        body, trail = self.breadcrumb_nav()

        visible_text = re.sub(r"<[^>]+>", " ", trail)
        self.assertNotIn("/", visible_text)
        self.assertNotIn("aria-hidden", trail)
        # The shared stylesheet draws the separator with empty alternative
        # text, so assistive technology never announces it.
        self.assertTrue(links_the_design_system(body))
        self.assertIn('content: "/" / ""', DESIGN_SYSTEM_CSS.read_text(encoding="utf-8"))
