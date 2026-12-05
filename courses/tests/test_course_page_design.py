"""Contracts for the design system course page (issue #179, mockup 6b).

The hero is the course family landing's -- the title, the cohort's own
dateline, the course's written promise and one primary action -- and the
cohort's workspace opens under it with its own navigation row and the Homework
and Projects tables whose deadlines and states are all readable at once.
Mockup 6b's centred hero and single module accordion are not part of that
contract; its colours, pills, mono labels and panels are.
"""

import re
from datetime import date

from django.urls import reverse

from courses.course_page_content import (
    cohort_delivery_fact,
    cohort_facts,
    course_modules,
    submission_progress,
)
from courses.models import (
    Cohort,
    DeliveryMode,
    HomeworkState,
    ProjectState,
    RegistrationCampaign,
    SharedCurriculum,
    SharedModule,
)
from courses.tests.course_view_base import CourseDetailViewTestBase, credentials
from courses.views.course_primary_action import cohort_primary_action


class CoursePageEditorialContentTests(CourseDetailViewTestBase):
    def test_the_dateline_names_a_live_cohort_by_its_start_and_nothing_derived(self):
        self.course.start_date = date(2027, 1, 18)
        self.course.end_date = date(2027, 4, 12)

        facts = cohort_facts(self.course, today=date(2026, 12, 5))

        # The calendar span is not the length of the course, so no week count
        # is derived from it, and the end date is left to the schedule.
        self.assertEqual(
            [(fact.label, fact.value) for fact in facts],
            [
                ("Live cohort", "Starts Jan 18, 2027"),
            ],
        )

    def test_the_dateline_reads_the_cohort_against_today(self):
        self.course.start_date = date(2027, 1, 18)

        under_way = cohort_delivery_fact(self.course, today=date(2027, 1, 18))

        self.assertEqual(
            (under_way.label, under_way.value), ("Live cohort", "Started Jan 18, 2027")
        )

        # An edition whose end date has passed reads as finished even before
        # its flag is set, the way the family landing's edition rows do.
        self.course.end_date = date(2027, 4, 12)
        finished = cohort_delivery_fact(self.course, today=date(2027, 4, 13))

        self.assertEqual((finished.label, finished.value), ("Finished", "Jan 18 — Apr 12, 2027"))

    def test_a_self_paced_edition_says_so_without_a_date(self):
        self.course.delivery_mode = DeliveryMode.SELF_PACED.value

        facts = cohort_facts(self.course, today=date(2026, 12, 5))

        self.assertEqual(
            [(fact.label, fact.value) for fact in facts], [("Self-paced", "Start anytime")]
        )

    def test_the_published_registration_count_follows_when_there_is_one(self):
        self.course.start_date = date(2027, 1, 18)

        facts = cohort_facts(self.course, today=date(2026, 12, 5), registered=643)

        self.assertEqual(facts[-1].label, "Registered")
        self.assertEqual(facts[-1].value, "643 people")
        # An empty count is not a fact worth a line.
        self.assertEqual(len(cohort_facts(self.course, today=date(2026, 12, 5), registered=0)), 1)

    def test_an_undated_cohort_draws_no_dateline(self):
        self.assertIsNone(self.course.start_date)

        self.assertEqual(cohort_facts(self.course, today=date(2026, 12, 5)), ())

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
        self.assertEqual(re.findall(r'<link[^>]+rel="stylesheet"', body), [])

    def test_course_page_leaks_no_unrendered_template_syntax(self):
        body = self.client.get(self.course_url()).content.decode()

        for leak in ("{#", "#}", "{%", "%}", "{{", "}}"):
            with self.subTest(token=leak):
                self.assertNotIn(leak, body)

    def test_homework_and_projects_are_two_tables_of_open_rows(self):
        """The arrangement the page carried before the port, restored.

        Homework and projects are separate sections again, each a dashed row
        list with a caption row, and every deadline and state is on the page at
        once instead of behind a disclosure.
        """

        response = self.client.get(self.course_url())
        body = response.content.decode()
        page = body[body.index("<main") : body.index("</main>")]

        homework_count = len(response.context["homeworks"])
        project_count = len(response.context["projects"])
        self.assertContains(response, 'id="homework-heading"')
        self.assertContains(response, 'id="projects-heading"')
        self.assertEqual(
            len(re.findall(r'class="row-list course-rows\s+course-rows--guest\s*"', page)),
            2,
        )
        self.assertContains(response, 'class="list-row course-rows-head"', count=2)
        self.assertContains(
            response,
            'class="list-row"',
            count=homework_count + project_count,
        )
        # Guests do not see personal status pills or "Not submitted" / "Already scored".
        self.assertNotContains(response, 'class="status-pill')
        self.assertNotContains(response, "Already scored")
        self.assertNotContains(response, "Not submitted")
        # Nothing on the page has to be opened to read a deadline or a state.
        self.assertNotIn("<details", page)

    def test_header_has_one_primary_action_and_cohort_tabs(self):
        self.import_materials()

        response = self.client.get(self.course_url())
        body = response.content.decode()
        actions_start = body.index('class="course-actions"')
        actions_end = body.index("</div>", actions_start)
        actions_block = body[actions_start:actions_end]

        # One CTA button in the header actions; workspace links live in tabs.
        self.assertEqual(actions_block.count('class="cta'), 1)
        self.assertContains(response, 'class="cohort-tabs"')
        self.assertContains(response, 'aria-current="page">Overview</a>')
        self.assertContains(response, "Course leaderboard")
        self.assertContains(response, "Course dashboard")
        self.assertContains(response, "Project submissions")
        # The row wears the design system's own filter pill, one per destination,
        # rather than a pill of this page's own.
        self.assertContains(response, 'class="filter-pill interactive-lift"', count=4)
        self.assertNotContains(response, "cohort-tab\"")

    def test_a_course_row_carries_its_deadline_beside_its_title(self):
        homework = self.homeworks[-1]

        # Signed-in learners see deadline + personal status pill; guests see
        # deadline only without personal status pills.
        self.client.login(**credentials)
        response = self.client.get(self.course_url())
        body = response.content.decode()

        row = re.search(
            rf'<div class="list-row">(?:(?!</div>\s*</div>).)*?{re.escape(homework.title)}.*?'
            r'<div class="course-row-state">.*?</div>',
            body,
            re.DOTALL,
        )
        self.assertIsNotNone(row)
        self.assertIn('class="course-row-when"', row.group(0))
        self.assertIn('class="time-left"', row.group(0))
        self.assertIn('class="status-pill', row.group(0))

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
        for label in ("Overview", "Course leaderboard", "Course dashboard", "Project submissions"):
            self.assertIn(label, tabs_html)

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

    def test_the_dateline_is_absent_when_the_records_cannot_date_the_cohort(self):
        self.homeworks_queryset_cleanup()

        response = self.client.get(self.course_url())

        self.assertEqual(response.context["course_facts"], ())
        self.assertNotContains(response, 'class="course-when"')

    def test_the_dateline_is_read_from_the_cohort_record(self):
        self.course.start_date = date(2027, 1, 18)
        self.course.end_date = date(2027, 4, 12)
        self.course.save(update_fields=["start_date", "end_date"])

        response = self.client.get(self.course_url())

        dateline = re.search(
            r'<dl class="course-when">(.*?)</dl>', response.content.decode(), re.DOTALL
        )
        self.assertIsNotNone(dateline)
        assert dateline is not None
        # One fact, the verified start; no end date and no derived length.
        self.assertIn("Live cohort", dateline.group(1))
        self.assertIn("Jan 18, 2027", dateline.group(1))
        self.assertNotIn("Apr", dateline.group(1))
        self.assertNotIn("weeks", dateline.group(1))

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

    def test_the_navigation_never_repeats_the_primary_action(self):
        """No link on the page says the same thing twice."""
        module = self.import_materials()
        module_url = f'href="/courses/{self.course.course.slug}/{module.slug}"'

        body = self.client.get(self.course_url()).content.decode()

        self.assertEqual(body.count(module_url), 1)
        self.assertEqual(body.count("Course materials"), 0)

    def test_the_navigation_offers_the_materials_when_registration_does(self):
        module = self.import_materials()
        RegistrationCampaign.objects.create(
            slug="test-course", title="Test Course", current_course=self.course
        )

        response = self.client.get(self.course_url())

        # Registration is the primary action, so the materials need their own
        # way in: one secondary link, in the navigation row.
        self.assertContains(response, "Register for the cohort")
        self.assertContains(response, "Course materials")
        self.assertEqual(
            response.content.decode().count(
                f'href="/courses/{self.course.course.slug}/{module.slug}"'
            ),
            1,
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
        self.assertIn('content: "/" / ""', body)
