"""`/` branches on authentication: marketing for a visitor, the member home for a member.

The contracts asserted here are the ones `_docs/design/specs/signed-in-home.md`
names normatively: §3 (one URL, two branches, and the caching boundary between
them), §5 (the four data-driven states and the hide-don't-explain rule), and
§7.2 (the checklist's server-persisted, allowlisted dismissals).
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.template.defaultfilters import date as date_filter
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.services.timezones import SCHEDULE_DATETIME_FORMAT, format_user_datetime
from courses.course_page_content import course_modules, submission_progress
from courses.course_state import course_date
from courses.models.cohort import Cohort, Enrollment, RegistrationCampaign
from courses.models.curriculum import Unit, UnitReadState
from courses.models.homework import Homework, HomeworkState, Submission
from courses.models.learner_profile import LearnerProfile
from courses.models.project import Project, ProjectState, ProjectSubmission
from courses.services.member_home import coursework_for_cohorts
from courses.views.course_homeworks import get_homeworks_for_course
from courses.views.course_projects import get_projects_for_course
from test_support.course_catalog import make_cohort, make_family

MARKETING_HEADING = "Free courses and a community for learning data and AI"

# Every query the signed-in home may read, whatever the member holds: session,
# user and identity, the cohort union, enrollments, one homework and one project
# read for every active cohort, the next-edition campaigns, the catalogue, the
# checklist's profile, unconfirmed registrations and the upcoming events.  It
# was 62 for three courses and 94 for seventeen before the reads were batched.
MEMBER_HOME_QUERY_BUDGET = 18


def progress_from_cohort_page(member, cohort: Cohort):
    """The cohort page's own submitted-module count, the number the home must agree with."""

    return submission_progress(
        course_modules(
            get_homeworks_for_course(cohort, member), get_projects_for_course(cohort, member)
        )
    )


def _member(email: str = "member@example.invalid"):
    return get_user_model().objects.create_user(username=email, email=email)


def _module_cohort(*, slug: str, year: int, title: str) -> Cohort:
    family = make_family(slug, title)
    cohort = make_cohort(
        family,
        year,
        start_date=date(year, 1, 6),
        homework_count=2,
        module_titles=("Module one", "Module two"),
    )
    cohort.curriculum_format = "modules"
    cohort.save(update_fields=["curriculum_format"])
    for index, module in enumerate(cohort.modules.order_by("position")):
        Unit.objects.create(
            module=module,
            position=index,
            slug=f"unit-{index + 1}",
            title=f"Unit {index + 1}",
        )
    return cohort


def _profile_of(member):
    """The member's profile row, or ``None`` when no write created one."""

    return LearnerProfile.objects.filter(user=member).first()


class HomeBranchTests(TestCase):
    """§3: one URL, two branches, and no leakage between their caches."""

    def test_a_visitor_still_gets_the_marketing_home_with_no_cookie_or_csrf_token(self):
        response = self.client.get(reverse("home"))
        body = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertIn(MARKETING_HEADING, body)
        self.assertNotIn("Getting started", body)
        self.assertNotIn("Set-Cookie", response.headers)
        self.assertNotIn("csrf-token", body)

    def test_a_member_gets_the_member_home_and_it_is_never_cached(self):
        self.client.force_login(_member())

        response = self.client.get(reverse("home"))
        body = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "core/member_home.html")
        self.assertNotIn(MARKETING_HEADING, body)
        self.assertIn("private", response.headers["Cache-Control"])
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_the_member_home_leads_with_onboarding_when_there_are_no_courses(self):
        self.client.force_login(_member())

        body = self.client.get(reverse("home")).content.decode()

        self.assertIn("Getting started", body)
        # §2/§5: an empty section is omitted, never rendered as "nothing here yet".
        self.assertNotIn("Your courses", body)
        self.assertNotIn("Due soon", body)
        self.assertNotIn("Your finished courses", body)


class MemberHomeStateTests(TestCase):
    """§5: what the page says about the courses a member is actually in."""

    def setUp(self):
        self.member = _member()
        self.client.force_login(self.member)

    def test_an_active_enrolment_becomes_a_row_linking_to_the_resume_target(self):
        cohort = _module_cohort(slug="llm-zoomcamp", year=2026, title="LLM Zoomcamp")
        Enrollment.objects.create(student=self.member, course=cohort)
        first_unit, second_unit = Unit.objects.filter(module__cohort=cohort).order_by(
            "module__position", "position"
        )

        body = self.client.get(reverse("home")).content.decode()

        self.assertIn("Your courses", body)
        # Enrolled versus registered is an internal split, never a label.
        self.assertNotIn(">enrolled</span>", body)
        self.assertNotIn(">registered</span>", body)
        # No unit read yet, so the row opens the first unit.
        first_url = self._unit_url(cohort, first_unit)
        self.assertIn(f'<a class="course-link" href="{first_url}">{cohort.title}</a>', body)

        UnitReadState.objects.create(user=self.member, unit=first_unit)

        body = self.client.get(reverse("home")).content.decode()
        self.assertIn(f'href="{self._unit_url(cohort, second_unit)}"', body)

    def test_the_page_opens_on_its_content_with_a_hidden_page_heading(self):
        """The hero band is gone; the h1 stays for structure, visually hidden."""

        body = self.client.get(reverse("home")).content.decode()

        # No header band element (the shared stylesheet may still name the class).
        self.assertNotRegex(body, r'class="[^"]*\bcontent-page-header\b')
        self.assertEqual(body.count("<h1"), 1)
        self.assertIn('<h1 class="sr-only" id="member-home-heading">', body)
        self.assertNotIn("Welcome back", body)
        self.assertNotIn("Pick up where you left off", body)

    @staticmethod
    def _unit_url(cohort: Cohort, unit: Unit) -> str:
        return reverse(
            "cohort_unit",
            kwargs={
                "course_slug": cohort.course.slug,
                "cohort_identifier": cohort.identifier,
                "module_slug": unit.module.slug,
                "unit_slug": unit.slug,
            },
        )

    def test_an_unfinished_checklist_leads_and_the_ready_card_follows_the_courses(self):
        cohort = _module_cohort(slug="zoomcamp-first", year=2026, title="Zoomcamp First")
        Enrollment.objects.create(student=self.member, course=cohort)

        body = self.client.get(reverse("home")).content.decode()
        self.assertLess(body.index('id="checklist-heading"'), body.index("Your courses"))

        self.member.home_dismissals = {
            "getting_started_skip_slack": True,
            "getting_started_skip_profile": True,
        }
        self.member.save(update_fields=["home_dismissals"])
        body = self.client.get(reverse("home")).content.decode()
        self.assertIn("You're ready to go", body)
        self.assertGreater(body.index('id="checklist-heading"'), body.index("Your courses"))

    def test_a_slack_click_without_joining_keeps_the_unfinished_checklist_on_top(self):
        """Owner 2026-12-09: the checklist left the home though Slack was never joined.

        Clicking "Join Slack" on the home or the cohort page used to store
        ``getting_started_slack_done``; with a course and a profile that made
        the checklist "complete", so it dropped below the courses as the ready
        card.  Slack is now done only when the member is in Slack or has asked
        to join, and it is the last item, linking to the Slack join flow.
        """

        from django.apps import apps

        cohort = _module_cohort(slug="zoomcamp-slack", year=2026, title="Zoomcamp Slack")
        Enrollment.objects.create(student=self.member, course=cohort)
        LearnerProfile.objects.update_or_create(
            user=self.member,
            defaults={
                "certificate_name": "Ada Lovelace",
                "country": "Germany",
                "registration_role": "data_engineer",
            },
        )
        # What an account carries after the old click-to-complete link.
        self.member.home_dismissals = {"getting_started_slack_done": True}
        self.member.save(update_fields=["home_dismissals"])

        body = self.client.get(reverse("home")).content.decode()
        start = body.index('id="checklist-heading"')
        card = body[start : body.index("</section>", start)]
        self.assertNotIn("You're ready to go", body)
        self.assertLess(start, body.index("Your courses"))
        self.assertIn("2 of 3 done", card)
        rows = card.split('class="list-row checklist-row')[1:]
        self.assertEqual(len(rows), 3)
        self.assertIn("Join the DataTalks.Club Slack", rows[-1])
        # The Join Slack action is the centralized /slack join panel (intake 2955fb98).
        from onboarding.slack_join import join_url

        self.assertIn(f'href="{join_url()}"', rows[-1])
        self.assertNotIn(f'href="{reverse("slack")}"', card)
        self.assertNotIn('name="redirect_to"', card)

        application = apps.get_model("slack_access", "Application")
        request = application.objects.create(user=self.member)
        body = self.client.get(reverse("home")).content.decode()
        self.assertIn("You're ready to go", body)

        request.state = "rejected"
        request.save(update_fields=["state"])
        body = self.client.get(reverse("home")).content.decode()
        self.assertNotIn("You're ready to go", body)

        request.delete()
        apps.get_model("slack_access", "Membership").objects.create(
            user=self.member, slack_user_id="U0SLACK"
        )
        body = self.client.get(reverse("home")).content.decode()
        self.assertIn("You're ready to go", body)

    def test_the_checklist_marks_done_items_and_leaves_one_action_per_open_item(self):
        self.member.home_dismissals = {"getting_started_skip_slack": True}
        self.member.save(update_fields=["home_dismissals"])

        body = self.client.get(reverse("home")).content.decode()
        start = body.index('id="checklist-heading"')
        card = body[start : body.index("</section>", start)]

        self.assertIn("1 of 3 done", card)
        self.assertEqual(card.count("checklist-mark checklist-mark-done"), 1)
        self.assertEqual(card.count("checklist-row-done"), 1)
        # The done item is quiet: no description and no action of its own.
        self.assertNotIn("Where course questions get asked and answered.", card)
        self.assertNotIn("Join Slack", card)
        self.assertEqual(card.count("cta cta-primary cta-compact"), 2)
        self.assertNotIn('role="progressbar"', card)
        self.assertNotIn("mono-", card)

    # An editor's homework state change reaches members through the ~45 s
    # member-home entry's TTL; this test is about the builder, so it is off.
    @override_settings(MEMBER_HOME_CONTEXT_TTL=0)
    def test_an_open_homework_deadline_reaches_the_card_and_a_submitted_one_does_not(self):
        cohort = _module_cohort(slug="ml-zoomcamp", year=2026, title="ML Zoomcamp")
        Enrollment.objects.create(student=self.member, course=cohort)
        due = timezone.now() + timedelta(days=3)
        Homework.objects.filter(course=cohort).update(
            state=HomeworkState.CLOSED.value, due_date=due
        )
        homework = Homework.objects.filter(course=cohort).order_by("id").first()
        assert homework is not None
        homework.state = HomeworkState.OPEN.value
        homework.save(update_fields=["state"])

        body = self.client.get(reverse("home")).content.decode()

        self.assertIn("Next deadline", body)

        homework.state = HomeworkState.CLOSED.value
        homework.save(update_fields=["state"])
        body = self.client.get(reverse("home")).content.decode()
        self.assertNotIn("Next deadline", body)

    def _two_active_cohorts_with_deadlines(self, *, first_due, second_due):
        self.member.preferred_timezone = "Europe/Berlin"
        self.member.save(update_fields=["preferred_timezone"])
        for slug, title, due in (
            ("ml-zoomcamp", "ML Zoomcamp", first_due),
            ("de-zoomcamp", "DE Zoomcamp", second_due),
        ):
            cohort = _module_cohort(slug=slug, year=2026, title=title)
            Enrollment.objects.create(student=self.member, course=cohort)
            Homework.objects.filter(course=cohort).update(
                state=HomeworkState.OPEN.value, due_date=due
            )

    @override_settings(MEMBER_HOME_CONTEXT_TTL=0)
    def test_deadlines_are_written_in_the_schedule_form_in_the_members_timezone(self):
        """One instant, one form: the home writes a deadline the way the course pages do."""
        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        due = now + timedelta(days=3)
        self._two_active_cohorts_with_deadlines(first_due=due, second_due=due)

        body = self.client.get(reverse("home")).content.decode()

        local_due = due.astimezone(ZoneInfo("Europe/Berlin"))
        raw_offset = local_due.strftime("%z")
        offset = f"GMT{raw_offset[:3]}:{raw_offset[3:]}"
        expected = f"{local_due:{SCHEDULE_DATETIME_FORMAT}} {offset}"
        self.assertIn("Due soon", body)
        # Both the "Due soon" rows and the course rows' "Next deadline".
        self.assertGreaterEqual(body.count(f">{expected}<"), 4)
        self.assertIn('<span class="deadline-stamp">Next deadline <time datetime="', body)
        self.assertIn(f'title="{offset} Europe/Berlin"', body)
        self.assertIn('data-local-deadline="schedule"', body)
        # The long form ("20 December 2026 (Sun), 21:00") is gone from the page.
        self.assertNotIn('data-local-deadline="datetime"', body)
        self.assertNotIn(format_user_datetime(due, self.member), body)

    @override_settings(MEMBER_HOME_CONTEXT_TTL=0)
    def test_due_soon_leads_the_course_list_and_names_the_timezone_once(self):
        due = timezone.now() + timedelta(days=3)
        self._two_active_cohorts_with_deadlines(first_due=due, second_due=due)

        body = self.client.get(reverse("home")).content.decode()

        self.assertLess(
            body.index('id="due-soon-heading"'), body.index('id="your-courses-heading"')
        )
        self.assertEqual(body.count("data-deadline-timezone-note"), 1)
        note = body.index("data-deadline-timezone-note")
        self.assertLess(note, body.index('id="your-courses-heading"'))
        self.assertIn(
            'Deadlines are shown in your <a class="band-link" '
            'href="/accounts/settings/#display-preferences-section">account timezone</a>.',
            body,
        )

    @override_settings(MEMBER_HOME_CONTEXT_TTL=0)
    def test_one_course_names_the_timezone_under_the_course_list(self):
        """With one active cohort there is no "Due soon"; the row's deadline still
        says which timezone it is in."""
        cohort = _module_cohort(slug="ml-zoomcamp", year=2026, title="ML Zoomcamp")
        Enrollment.objects.create(student=self.member, course=cohort)
        Homework.objects.filter(course=cohort).update(
            state=HomeworkState.OPEN.value, due_date=timezone.now() + timedelta(days=3)
        )

        body = self.client.get(reverse("home")).content.decode()

        self.assertNotIn("Due soon", body)
        self.assertIn("Next deadline", body)
        self.assertEqual(body.count("data-deadline-timezone-note"), 1)
        self.assertGreater(
            body.index("data-deadline-timezone-note"), body.index('id="your-courses-heading"')
        )

    def test_no_deadline_means_no_timezone_note(self):
        cohort = _module_cohort(slug="ml-zoomcamp", year=2026, title="ML Zoomcamp")
        Enrollment.objects.create(student=self.member, course=cohort)
        Homework.objects.filter(course=cohort).update(state=HomeworkState.CLOSED.value)

        body = self.client.get(reverse("home")).content.decode()

        self.assertIn("Your courses", body)
        self.assertNotIn("data-deadline-timezone-note", body)

    def test_course_rows_are_list_rows_that_do_not_move_on_hover(self):
        """A course row is a list row, not a card: the whole row stays a link
        with its arrow, but hover never shifts or lifts it, and the countdown
        is separated from the deadline it follows."""
        cohort = _module_cohort(slug="ml-zoomcamp", year=2026, title="ML Zoomcamp")
        Enrollment.objects.create(student=self.member, course=cohort)
        Homework.objects.filter(course=cohort).update(
            state=HomeworkState.OPEN.value, due_date=timezone.now() + timedelta(days=3)
        )

        body = self.client.get(reverse("home")).content.decode()

        row = re.search(r'<article class="([^"]*your-course-row[^"]*)"', body)
        assert row is not None, "the course row is missing"
        classes = row.group(1).split()
        self.assertIn("list-row", classes)
        self.assertIn("interactive-card", classes)
        self.assertIn("stretched-card-link", classes)
        self.assertNotIn("interactive-lift", classes)
        self.assertIn('class="deadline-stamp"', body)
        self.assertIn('class="time-left time-left--inline"', body)
        self.assertNotIn(".member-home-section .time-left:not(:empty)::before", body)

    def test_a_cohort_that_has_not_started_reads_as_registered_and_not_yet_open(self):
        family = make_family("upcoming-zoomcamp", "Upcoming Zoomcamp")
        cohort = make_cohort(
            family,
            2027,
            start_date=timezone.localdate() + timedelta(days=30),
        )
        cohort.registration_url = "https://example.invalid/register"
        cohort.save(update_fields=["registration_url"])
        Enrollment.objects.create(student=self.member, course=cohort)

        body = self.client.get(reverse("home")).content.decode()

        self.assertIn("Materials aren't published yet.", body)
        self.assertNotIn("Next deadline", body)

    def _upcoming_cohort(self, slug: str, title: str, year: int, days: int) -> Cohort:
        family = make_family(slug, title)
        cohort = make_cohort(
            family,
            year,
            start_date=timezone.localdate() + timedelta(days=days),
        )
        cohort.registration_url = "https://example.invalid/register"
        cohort.save(update_fields=["registration_url"])
        Enrollment.objects.create(student=self.member, course=cohort)
        return cohort

    def test_upcoming_cohorts_say_when_they_start_and_claim_no_progress(self):
        self._upcoming_cohort("later-zoomcamp", "Later Zoomcamp", 2027, days=60)
        sooner = self._upcoming_cohort("sooner-zoomcamp", "Sooner Zoomcamp", 2027, days=30)

        body = self.client.get(reverse("home")).content.decode()

        self.assertIn("Sooner Zoomcamp", body)
        # The course pages' one date form ("Mon 18 Jan 2027"), not the locale default.
        self.assertIn(f"Starts {course_date(sooner.start_date)}", body)
        self.assertNotIn(f"Starts {date_filter(sooner.start_date)}", body)
        self.assertNotIn("modules submitted", body)
        self.assertNotIn("Next deadline", body)

    def test_an_upcoming_cohort_beside_a_finished_one_still_reads_honestly(self):
        family = make_family("done-zoomcamp", "Done Zoomcamp")
        finished = make_cohort(family, 2025, start_date=date(2025, 5, 5))
        finished.finished = True
        finished.save(update_fields=["finished"])
        Enrollment.objects.create(student=self.member, course=finished)
        self._upcoming_cohort("next-zoomcamp", "Next Zoomcamp", 2027, days=30)

        body = self.client.get(reverse("home")).content.decode()

        self.assertIn("Your courses", body)
        self.assertIn("Next Zoomcamp", body)
        self.assertIn("Your finished courses", body)

    def test_only_finished_cohorts_show_the_score_and_certificate(self):
        family = make_family("mlops-zoomcamp", "MLOps Zoomcamp")
        cohort = make_cohort(family, 2025, start_date=date(2025, 5, 5))
        cohort.finished = True
        cohort.first_homework_scored = True
        cohort.save(update_fields=["finished", "first_homework_scored"])
        Enrollment.objects.create(
            student=self.member,
            course=cohort,
            total_score=87,
            certificate_url="https://example.invalid/cert.pdf",
        )

        body = self.client.get(reverse("home")).content.decode()

        self.assertNotIn("Your courses", body)
        self.assertIn("Your finished courses", body)
        self.assertIn("87", body)
        self.assertIn("https://example.invalid/cert.pdf", body)


@override_settings(MEMBER_HOME_CONTEXT_TTL=0)
class MemberHomeQueryBudgetTests(TestCase):
    """The member home reads a fixed number of queries per cohort, not per item.

    These budgets are for building the context (a cold request); the per-member
    cache in front of it is ``MemberHomeContextCacheTests``.
    """

    def test_more_homework_in_a_cohort_does_not_cost_more_queries(self):
        member = _member()
        self.client.force_login(member)
        family = make_family("scaling-zoomcamp", "Scaling Zoomcamp")
        cohort = make_cohort(family, 2026, start_date=date(2026, 1, 6), homework_count=2)
        Enrollment.objects.create(student=member, course=cohort)

        # The page reads the editorial catalogue, whose records are cached
        # against a stamp over the synced rows. Neither measurement below adds
        # a synced row, so only the first request in the process pays that read
        # and an unwarmed baseline would be one query larger than the cohort it
        # is compared against. Warm it first; the budget is about per-item
        # growth, not about who happens to fill the cache.
        self._queries(reverse("home"))

        small = self._queries(reverse("home"))

        due = datetime(2026, 9, 30, 12, 0, tzinfo=UTC)
        for index in range(20):
            Homework.objects.create(
                course=cohort,
                slug=f"extra-hw{index}",
                title=f"Extra homework {index}",
                due_date=due + timedelta(days=index),
                state=HomeworkState.OPEN.value,
            )

        large = self._queries(reverse("home"))

        self.assertEqual(small, large)

    def test_more_cohorts_do_not_cost_more_queries(self):
        """The owner's "it takes forever": the cost was per cohort, and per event.

        Each active cohort used to read its homework, projects, drafts and
        deadlines twice over, each finished one its enrollment and campaign,
        and the upcoming-events strip rebuilt every published event whenever
        anyone registered for one.  Now the page reads a fixed set of queries
        whatever the member holds.
        """

        member = _member()
        self.client.force_login(member)
        future = timezone.now() + timedelta(days=5)

        def active(slug: str) -> Cohort:
            cohort = make_cohort(
                make_family(slug, slug.title()),
                2026,
                start_date=date(2026, 1, 6),
                homework_count=3,
                project_count=2,
            )
            Homework.objects.filter(course=cohort).update(
                state=HomeworkState.OPEN.value, due_date=future
            )
            Project.objects.filter(course=cohort).update(
                state=ProjectState.COLLECTING_SUBMISSIONS.value, submission_due_date=future
            )
            enrollment = Enrollment.objects.create(student=member, course=cohort)
            Submission.objects.create(
                homework=Homework.objects.filter(course=cohort).earliest("id"),
                student=member,
                enrollment=enrollment,
            )
            return cohort

        def finished(slug: str) -> Cohort:
            family = make_family(slug, slug.title())
            cohort = make_cohort(family, 2024, start_date=date(2024, 1, 6))
            cohort.finished = True
            cohort.first_homework_scored = True
            cohort.registration_url = f"https://courses.datatalks.club/register/{slug}/"
            cohort.save(update_fields=["finished", "first_homework_scored", "registration_url"])
            RegistrationCampaign.objects.create(slug=slug, title=family.title)
            Enrollment.objects.create(student=member, course=cohort, total_score=50)
            return cohort

        active("first-zoomcamp")
        finished("first-finished")
        self._queries(reverse("home"))
        small = self._queries(reverse("home"))

        for index in range(4):
            active(f"more-zoomcamp-{index}")
            finished(f"more-finished-{index}")
        large = self._queries(reverse("home"))

        self.assertEqual(small, large)
        self.assertLessEqual(large, MEMBER_HOME_QUERY_BUDGET)
        # The batched reads still say everything the per-cohort ones did.
        body = self.client.get(reverse("home")).content.decode()
        self.assertEqual(body.count("Register for the next edition"), 5)
        self.assertEqual(body.count("1 of 5 modules submitted"), 5)

    def test_batched_progress_and_deadlines_match_the_cohort_page_rules(self):
        member = _member()
        self.client.force_login(member)
        future = timezone.now() + timedelta(days=5)
        cohort = make_cohort(
            make_family("rules-zoomcamp", "Rules Zoomcamp"),
            2026,
            start_date=date(2026, 1, 6),
            homework_count=2,
            project_count=1,
        )
        Homework.objects.filter(course=cohort).update(
            state=HomeworkState.OPEN.value, due_date=future
        )
        project = Project.objects.get(course=cohort)
        project.state = ProjectState.COLLECTING_SUBMISSIONS.value
        project.submission_due_date = future + timedelta(days=1)
        project.save(update_fields=["state", "submission_due_date"])
        enrollment = Enrollment.objects.create(student=member, course=cohort)
        first, second = Homework.objects.filter(course=cohort).order_by("id")
        Submission.objects.create(homework=first, student=member, enrollment=enrollment)
        # A volunteer-review-only entry is on the cohort page's module list as
        # submitted, but it is not a hand-in, so the deadline still stands.
        ProjectSubmission.objects.create(
            project=project,
            student=member,
            enrollment=enrollment,
            github_link="https://github.com/example/project",
            volunteer_review_only=True,
        )

        coursework = coursework_for_cohorts(member, [cohort], timezone.now())[cohort.id]

        assert coursework.progress is not None
        self.assertEqual((coursework.progress.submitted, coursework.progress.total), (2, 3))
        self.assertEqual(
            [item.title for item in coursework.deadlines], [second.title, project.title]
        )
        self.assertEqual(
            coursework.progress,
            progress_from_cohort_page(member, cohort),
        )

    def _queries(self, url: str) -> int:
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return len(captured)


def pickle_error() -> Exception:
    import pickle

    return pickle.UnpicklingError("truncated entry")


class MemberHomeContextCacheTests(TestCase):
    """Intake 7e1c92f6: the built context is cached per member (15 min since 949f18e6).

    A warm request reads at most five statements (it was 13-15), the member's
    own enrolment, submission, registration, lesson-read and account writes
    clear it (registration confirm paths by hand: see
    courses.tests.test_registration_confirm_latency),
    and one member's entry is never served to another.
    """

    WARM_STATEMENT_BUDGET = 5
    #: Intake 3d5da444's acceptance bound for a repeat signed-in home request.
    ACCEPTANCE_STATEMENT_BUDGET = 7

    def setUp(self):
        from courses.services.member_home_cache import _backend

        _backend().clear()
        self.member = _member()
        self.client.force_login(self.member)
        self.cohort = make_cohort(
            make_family("cache-zoomcamp", "Cache Zoomcamp"),
            2026,
            start_date=date(2026, 1, 6),
            homework_count=2,
        )
        Homework.objects.filter(course=self.cohort).update(
            state=HomeworkState.OPEN.value, due_date=timezone.now() + timedelta(days=3)
        )
        self.enrollment = Enrollment.objects.create(student=self.member, course=self.cohort)

    def _get(self, client=None):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as captured:
            response = (client or self.client).get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        # The test settings keep the page-cache generation in a database
        # table; production keeps it in Redis, so it is no statement there.
        statements = [
            q["sql"]
            for q in captured.captured_queries
            if "django_anonymous_page_cache" not in q["sql"]
        ]
        # A member-home GET never writes: any data-changing statement would
        # route the rest of the render to the primary and pin the member's
        # next requests there (``core.db_router``).
        from core.db_router import _is_write_sql

        self.assertEqual([s for s in statements if _is_write_sql(s)], [], statements)
        return response.content.decode(), statements

    def test_ttl_is_an_hour(self):
        # Intakes 949f18e6, 3d5da444: 45 s, then 15 min, meant a repeat visit mostly missed.
        from unittest.mock import patch

        from courses.services import member_home_cache

        self.assertEqual(member_home_cache.MEMBER_HOME_CONTEXT_TTL, 60 * 60)
        backend = member_home_cache._backend()
        with patch.object(backend, "set", wraps=backend.set) as stored:
            self.client.get(reverse("home"))
        key = member_home_cache.member_home_key(self.member.pk)
        ttls = [call.args[2] for call in stored.call_args_list if call.args[0] == key]
        self.assertEqual(ttls, [member_home_cache.MEMBER_HOME_CONTEXT_TTL])

    def test_a_repeat_visit_ten_minutes_later_is_served_from_the_entry(self):
        from unittest.mock import patch

        self._get()
        later = timezone.now() + timedelta(minutes=10)
        with (
            patch("django.core.cache.backends.locmem.time.time", return_value=later.timestamp()),
            self.assertLogs("courses.services.member_home_cache", "INFO") as logs,
        ):
            _, statements = self._get()
        self.assertLessEqual(len(statements), self.WARM_STATEMENT_BUDGET)
        self.assertIn("hit", [getattr(r, "member_home_cache", None) for r in logs.records])

    def test_a_hit_on_another_worker_minutes_later_shows_the_events_within_budget(self):
        # Intake 3d5da444: in production a warm home ran 8 statements, because
        # the upcoming-events strip lived per process for 30 s and was re-read
        # (events, hosts, sponsors, counts) by whichever worker took the request.
        from unittest.mock import patch

        from events.identity import create_event_identity
        from events.queries import _UPCOMING_LINKS_CACHE
        from test_support.event_pictures import TEST_EVENT_DESCRIPTION, TEST_EVENT_PICTURE

        create_event_identity(
            picture=TEST_EVENT_PICTURE,
            description=TEST_EVENT_DESCRIPTION,
            event_type="webinar",
            speakers=[("synthetic-speaker", "Synthetic Speaker")],
            title="Strip Webinar",
            starts_at=timezone.now() + timedelta(days=2),
            ends_at=None,
            source_repository="DataTalksClub/test",
            source_revision="a" * 40,
            source_key="member-home-strip",
            status="upcoming",
        )
        now = timezone.now().replace(minute=10)
        with patch("django.utils.timezone.now", return_value=now):
            cold_body, _ = self._get()
        self.assertIn("Strip Webinar", cold_body)
        # Another worker, three minutes later: its process-local copies are gone.
        _UPCOMING_LINKS_CACHE.clear()
        later = now + timedelta(minutes=3)
        import time

        monotonic_later = time.monotonic() + 180
        with (
            patch("django.utils.timezone.now", return_value=later),
            patch("django.core.cache.backends.locmem.time.time", return_value=later.timestamp()),
            patch("core.ttl_cache._wall_clock", return_value=later.timestamp()),
            patch("core.ttl_cache._monotonic", return_value=monotonic_later),
            patch("time.monotonic", return_value=monotonic_later),
            self.assertLogs("courses.services.member_home_cache", "INFO") as logs,
        ):
            body, statements = self._get()
        self.assertEqual(self._outcomes(logs), ["hit"])
        self.assertIn("Strip Webinar", body)
        self.assertFalse(
            any('"cb_events_' in sql or "events_" in sql for sql in statements), statements
        )
        self.assertLessEqual(len(statements), self.ACCEPTANCE_STATEMENT_BUDGET, statements)

    def test_a_release_that_keeps_the_context_shape_keeps_the_entry(self):
        with override_settings(SOURCE_SHA="a" * 40):
            self._get()
        with (
            override_settings(SOURCE_SHA="b" * 40),
            self.assertLogs("courses.services.member_home_cache", "INFO") as logs,
        ):
            _, statements = self._get()
        self.assertEqual(
            [
                getattr(r, "member_home_cache", None)
                for r in logs.records
                if r.msg == "member_home_context"
            ],
            ["hit"],
        )
        self.assertLessEqual(len(statements), self.WARM_STATEMENT_BUDGET)

    def test_a_release_that_changes_the_context_shape_misses(self):
        from unittest.mock import patch

        self._get()
        for target in (
            "core.shared_public_cache.migration_fingerprint",
            "core.shared_public_cache.source_digest",
        ):
            with (
                self.subTest(target=target),
                patch(target, return_value=f"changed-{target}"),
                self.assertLogs("courses.services.member_home_cache", "INFO") as logs,
            ):
                self._get()
            outcomes = [
                getattr(r, "member_home_cache", None)
                for r in logs.records
                if r.msg == "member_home_context"
            ]
            self.assertEqual(outcomes, ["miss"])

    def _outcomes(self, logs):
        return [
            getattr(r, "member_home_cache", None)
            for r in logs.records
            if r.msg == "member_home_context"
        ]

    def _commit_write(self, label):
        from django.apps import apps

        from core.page_cache import _handle_model_write

        with self.captureOnCommitCallbacks(execute=True):
            _handle_model_write(sender=apps.get_model(label))

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_writes_the_context_never_reads_keep_the_entry(self):
        # Intake 3d5da444: keyed on the whole page-cache generation, an article
        # sync, an event edit or a settings change dropped every member's home.
        self._get()
        for label in (
            "content.synceddocument",
            "events.event",
            "core.operationalsetting",
            # 10 Dec 2026: a gallery enrichment import commits row by row.
            "courses.projectrepoenrichment",
            "courses.projectrepofacet",
        ):
            with self.subTest(model=label):
                self._commit_write(label)
                with self.assertLogs("courses.services.member_home_cache", "INFO") as logs:
                    _, statements = self._get()
                self.assertEqual(self._outcomes(logs), ["hit"])
                self.assertLessEqual(len(statements), self.ACCEPTANCE_STATEMENT_BUDGET, statements)

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_a_new_due_homework_shows_at_once(self):
        body, _ = self._get()
        self.assertIn("0 of 2 modules submitted", body)
        self._get()
        with self.captureOnCommitCallbacks(execute=True):
            Homework.objects.create(
                course=self.cohort,
                slug=f"{self.cohort.slug}-hw-new",
                title="Homework new",
                state=HomeworkState.OPEN.value,
                due_date=timezone.now() + timedelta(days=2),
            )
        with self.assertLogs("courses.services.member_home_cache", "INFO") as logs:
            body, _ = self._get()
        self.assertEqual(self._outcomes(logs), ["miss"])
        self.assertIn("0 of 3 modules submitted", body)

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_a_full_resave_without_changes_keeps_the_entry(self):
        # Intake d9d79ee0: a sync re-stating identical structure values must
        # not retire every member's entry (the 10-minute Sync bumps that drove
        # the 69% miss rate on prod).
        self._get()
        self.cohort.save()
        with self.assertLogs("courses.services.member_home_cache", "INFO") as logs:
            self._get()
        self.assertEqual(self._outcomes(logs), ["hit"])

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_a_full_save_that_changes_a_watched_value_misses(self):
        self._get()
        self.cohort.title = "Cache Zoomcamp, winter edition"
        self.cohort.save()
        with self.assertLogs("courses.services.member_home_cache", "INFO") as logs:
            self._get()
        self.assertEqual(self._outcomes(logs), ["miss"])

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_an_update_fields_save_without_changes_keeps_the_entry(self):
        self._get()
        self.cohort.save(update_fields=["title"])
        with self.assertLogs("courses.services.member_home_cache", "INFO") as logs:
            self._get()
        self.assertEqual(self._outcomes(logs), ["hit"])

    def test_a_new_submission_of_the_member_shows_at_once_on_a_warm_entry(self):
        self._get()
        _, warm = self._get()
        self.assertLessEqual(len(warm), self.ACCEPTANCE_STATEMENT_BUDGET, warm)
        Submission.objects.create(
            homework=Homework.objects.filter(course=self.cohort).earliest("id"),
            student=self.member,
            enrollment=self.enrollment,
        )
        body, _ = self._get()
        self.assertIn("1 of 2 modules submitted", body)

    def test_another_members_submission_keeps_the_entry(self):
        # One learner's homework save must not retire everyone's entry: member
        # rows drop only their own member's entry.
        self._get()
        stranger = _member("stranger@example.invalid")
        enrollment = Enrollment.objects.create(student=stranger, course=self.cohort)
        Submission.objects.create(
            homework=Homework.objects.filter(course=self.cohort).earliest("id"),
            student=stranger,
            enrollment=enrollment,
        )
        with self.assertLogs("courses.services.member_home_cache", "INFO") as logs:
            _, statements = self._get()
        self.assertEqual(self._outcomes(logs), ["hit"])
        self.assertLessEqual(len(statements), self.ACCEPTANCE_STATEMENT_BUDGET, statements)

    def test_a_read_shared_lesson_retires_the_readers_entry(self):
        # The self-paced card counts the reader's read lessons: a read lesson
        # is the reader's own row and retires the reader's entry at once.
        from courses.models import (
            SharedCurriculum,
            SharedLesson,
            SharedLessonReadState,
            SharedModule,
        )

        curriculum = SharedCurriculum.objects.create(
            course=self.cohort.course, parser_version="test"
        )
        module = SharedModule.objects.create(
            curriculum=curriculum, position=0, slug="01-module", title="Module 1"
        )
        lesson = SharedLesson.objects.create(
            module=module, position=0, slug="01-lesson", title="Lesson 1"
        )
        self._get()
        SharedLessonReadState.objects.create(user=self.member, shared_lesson=lesson)
        with self.assertLogs("courses.services.member_home_cache", "INFO") as logs:
            self._get()
        self.assertEqual(self._outcomes(logs), ["miss"])

    def test_the_entry_is_retired_at_the_next_hour(self):
        # Deadlines, open homework and cohort states are computed from the
        # clock: an entry never outlives the hour it was built in.
        from unittest.mock import patch

        self._get()
        later = timezone.now() + timedelta(hours=1)
        with (
            patch("courses.services.member_home_cache.timezone.now", return_value=later),
            self.assertLogs("courses.services.member_home_cache", "INFO") as logs,
        ):
            self._get()
        self.assertEqual(self._outcomes(logs), ["miss"])

    def test_an_entry_that_does_not_unpickle_is_a_miss(self):
        from unittest.mock import patch

        from courses.services import member_home_cache

        self._get()
        backend = member_home_cache._backend()
        with patch.object(backend, "get", side_effect=pickle_error()):
            with self.assertLogs("courses.services.member_home_cache", "INFO") as logs:
                body, _ = self._get()
        self.assertIn("Cache Zoomcamp", body)
        self.assertIn("miss", [getattr(r, "member_home_cache", None) for r in logs.records])

    def test_the_members_profile_change_clears_the_entry(self):
        from courses.services.member_home_cache import _backend, member_home_key

        key = member_home_key(self.member.pk)
        self._get()
        self.assertIsNotNone(_backend().get(key))
        LearnerProfile.objects.update_or_create(user=self.member, defaults={"role": "student"})
        self.assertIsNone(_backend().get(key))

    def test_a_warm_request_runs_at_most_five_statements_and_renders_the_same_page(self):
        cold_body, cold = self._get()
        warm_body, warm = self._get()

        self.assertGreater(len(cold), self.WARM_STATEMENT_BUDGET, cold)
        self.assertLessEqual(len(warm), self.WARM_STATEMENT_BUDGET, warm)
        self.assertFalse(any(sql.startswith('SELECT "courses_') for sql in warm), warm)
        # Same page, up to the per-response CSRF token.
        import re

        def unmasked(body):
            return re.sub(r'value="[A-Za-z0-9]{64}"', 'value="csrf"', body)

        self.assertEqual(unmasked(warm_body), unmasked(cold_body))
        self.assertIn("Cache Zoomcamp", warm_body)

    def test_the_members_submission_clears_the_entry(self):
        body, _ = self._get()
        self.assertIn("0 of 2 modules submitted", body)
        self._get()

        Submission.objects.create(
            homework=Homework.objects.filter(course=self.cohort).earliest("id"),
            student=self.member,
            enrollment=self.enrollment,
        )

        body, statements = self._get()
        self.assertIn("1 of 2 modules submitted", body)
        self.assertGreater(len(statements), self.WARM_STATEMENT_BUDGET)

    def test_the_members_enrolment_clears_the_entry(self):
        self._get()
        other = make_cohort(
            make_family("second-zoomcamp", "Second Zoomcamp"), 2026, start_date=date(2026, 1, 6)
        )
        self.assertNotIn("Second Zoomcamp", self._get()[0].split("Your courses", 1)[-1][:4000])

        Enrollment.objects.create(student=self.member, course=other)

        body, _ = self._get()
        start = body.index("Your courses")
        self.assertIn("Second Zoomcamp", body[start:])

    def test_unenrolment_and_account_writes_clear_the_entry(self):
        from courses.services.member_home_cache import _backend, member_home_key

        backend = _backend()
        key = member_home_key(self.member.pk)
        self._get()
        self.assertIsNotNone(backend.get(key))
        self.enrollment.delete()
        self.assertIsNone(backend.get(key))
        body, _ = self._get()
        self.assertNotIn("Your courses", body)
        self.assertIsNotNone(backend.get(key))
        self.member.home_dismissals = {"getting_started_skip_slack": True}
        self.member.save(update_fields=["home_dismissals"])
        self.assertIsNone(backend.get(key))

    def test_recording_a_login_keeps_the_members_context(self):
        from courses.services.member_home_cache import _backend, member_home_key

        self._get()
        key = member_home_key(self.member.pk)
        self.assertIsNotNone(_backend().get(key))
        self.member.last_login = timezone.now()
        self.member.save(update_fields=["last_login"])
        self.assertIsNotNone(_backend().get(key))
        with self.assertLogs("courses.services.member_home_cache", "INFO") as logs:
            self._get()
        self.assertEqual(self._outcomes(logs), ["hit"])

    def test_a_slack_join_request_clears_the_entry(self):
        from django.apps import apps

        from courses.services.member_home_cache import _backend, member_home_key

        key = member_home_key(self.member.pk)
        self._get()
        self.assertIsNotNone(_backend().get(key))
        apps.get_model("slack_access", "Application").objects.create(user=self.member)
        self.assertIsNone(_backend().get(key))

    def test_another_members_write_keeps_this_members_entry(self):
        from courses.services.member_home_cache import _backend, member_home_key

        self._get()
        stranger = _member("stranger@example.invalid")
        Enrollment.objects.create(student=stranger, course=self.cohort)
        self.assertIsNotNone(_backend().get(member_home_key(self.member.pk)))
        _, statements = self._get()
        self.assertLessEqual(len(statements), self.WARM_STATEMENT_BUDGET)

    def test_each_render_logs_whether_the_entry_was_served(self):
        with self.assertLogs("courses.services.member_home_cache", "INFO") as logs:
            self._get()
            self._get()
        outcomes = [
            getattr(r, "member_home_cache", None)
            for r in logs.records
            if r.msg == "member_home_context"
        ]
        self.assertEqual(outcomes, ["miss", "hit"])
        # The line names no member.
        self.assertFalse(any(str(self.member.pk) in r.getMessage() for r in logs.records))

    def test_one_members_entry_is_never_served_to_another(self):
        from django.test import Client

        from courses.services.member_home_cache import _backend, member_home_key

        mine, _ = self._get()
        self._get()
        stranger = _member("stranger@example.invalid")
        other_client = Client()
        other_client.force_login(stranger)

        theirs, statements = self._get(other_client)

        self.assertIn("Cache Zoomcamp", mine)
        self.assertNotIn("Your courses", theirs)
        self.assertIn("Getting started", theirs)
        self.assertGreater(len(statements), self.WARM_STATEMENT_BUDGET)
        # An entry under the stranger's key that names someone else (a key
        # collision, a bad write) is refused, never rendered.
        backend = _backend()
        forged = dict(backend.get(member_home_key(self.member.pk)))
        backend.set(member_home_key(stranger.pk), forged, 45)
        theirs, _ = self._get(other_client)
        self.assertNotIn("Your courses", theirs)
        self.assertEqual(backend.get(member_home_key(stranger.pk))["user"], stranger.pk)


class HomeDismissalTests(TestCase):
    """§7.2: skips are remembered server-side, for this member and no other."""

    def setUp(self):
        self.member = _member()
        self.other = _member("other@example.invalid")
        self.client.force_login(self.member)
        self.url = reverse("dismiss_home_item")

    def test_a_skip_is_persisted_on_the_member_who_pressed_it(self):
        response = self.client.post(self.url, {"key": "getting_started_skip_profile"})

        self.assertRedirects(response, reverse("home"))
        self.member.refresh_from_db()
        self.other.refresh_from_db()
        self.assertEqual(self.member.home_dismissals, {"getting_started_skip_profile": True})
        self.assertEqual(self.other.home_dismissals, {})

    def test_a_key_outside_the_allowlist_is_refused(self):
        response = self.client.post(self.url, {"key": "is_superuser"})

        self.assertEqual(response.status_code, 400)
        self.member.refresh_from_db()
        self.assertEqual(self.member.home_dismissals, {})

    def test_the_allowlist_holds_only_dismissals_a_member_can_actually_make(self):
        """Every key has a control behind it; §9's event nudge has no surface yet."""

        from accounts.home_dismissals import HOME_DISMISSAL_KEYS

        self.assertEqual(
            HOME_DISMISSAL_KEYS,
            frozenset(
                {
                    "getting_started_skip_course",
                    "getting_started_skip_slack",
                    "getting_started_skip_profile",
                    "getting_started_checklist",
                    # The cohort page's "Get set up" list.
                    "course_setup_youtube_done",
                    "course_setup_share_done",
                    "course_setup_dismissed",
                }
            ),
        )
        refused = self.client.post(self.url, {"key": "profile_nudge"})
        self.assertEqual(refused.status_code, 400)

    def test_a_course_page_dismissal_returns_to_that_course_page_only(self):
        back = self.client.post(
            self.url,
            {"key": "course_setup_dismissed", "return_to": "/courses/ml-zoomcamp/2026"},
        )
        self.assertRedirects(back, "/courses/ml-zoomcamp/2026", fetch_redirect_response=False)

        for unsafe in (
            "https://evil.example/courses/x",
            "//evil.example/courses/x",
            "/courses\\@evil.example",
            "/accounts/settings",
            "/\\evil.example/courses/",
        ):
            with self.subTest(return_to=unsafe):
                response = self.client.post(
                    self.url, {"key": "course_setup_dismissed", "return_to": unsafe}
                )
                self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)

    def test_a_dismissal_cannot_be_aimed_at_another_member(self):
        response = self.client.post(
            self.url,
            {"key": "getting_started_skip_slack", "user": self.other.pk},
        )

        self.assertEqual(response.status_code, 302)
        self.other.refresh_from_db()
        self.member.refresh_from_db()
        self.assertEqual(self.other.home_dismissals, {})
        self.assertEqual(self.member.home_dismissals, {"getting_started_skip_slack": True})

    def test_slack_is_no_dismissal_and_no_redirect_target(self):
        """Joining Slack is read from the join flow, never recorded on a click."""

        refused = self.client.post(
            self.url, {"key": "getting_started_slack_done", "redirect_to": "slack"}
        )
        self.assertEqual(refused.status_code, 400)

        response = self.client.post(
            self.url, {"key": "getting_started_skip_slack", "redirect_to": "slack"}
        )
        self.assertRedirects(response, reverse("home"))

    def test_an_unknown_destination_falls_back_to_the_home_page(self):
        response = self.client.post(
            self.url,
            {"key": "getting_started_skip_slack", "redirect_to": "https://example.invalid/"},
        )

        self.assertRedirects(response, reverse("home"))

    def test_the_endpoint_needs_a_session_and_a_post(self):
        self.client.logout()
        anonymous = self.client.post(self.url, {"key": "getting_started_skip_slack"})
        self.assertEqual(anonymous.status_code, 302)
        self.assertIn(reverse("login"), anonymous.headers["Location"])

        self.client.force_login(self.member)
        self.assertEqual(self.client.get(self.url).status_code, 405)


class AboutYouPageTests(TestCase):
    """§7.3: the slim onboarding page saves what it is given and requires nothing."""

    def setUp(self):
        self.member = _member()
        self.client.force_login(self.member)
        self.url = reverse("account_welcome")

    def test_the_page_requires_a_session(self):
        self.client.logout()

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response.headers["Location"])

    def test_country_and_role_use_the_widgets_registration_uses(self):
        """§7.3 names both: a plain text pair would store what registration rejects."""

        LearnerProfile.objects.update_or_create(
            user=self.member, defaults={"registration_role": "data_engineer"}
        )

        body = self.client.get(self.url).content.decode()

        # Country is the registration form's combobox, hook for hook.
        self.assertIn("data-country-combobox-input", body)
        self.assertIn('id="country-options-json"', body)
        self.assertIn("data-country-combobox-panel", body)
        self.assertIn("country_combobox.js", body)
        # Role is a select over the registration role vocabulary, so the page
        # reads "Data Engineer" rather than the stored "data_engineer".
        self.assertIn('<option value="data_engineer" selected>Data Engineer</option>', body)
        self.assertIn('<option value="ml_engineer">ML Engineer</option>', body)

    def test_a_country_registration_would_reject_is_refused_here_too(self):
        response = self.client.post(
            self.url,
            {"certificate_name": "Ada Lovelace", "country": "Nowhere"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Select a valid country.")
        self.member.refresh_from_db()
        profile = _profile_of(self.member)
        self.assertEqual((profile.country if profile else "") or "", "")

    def test_saving_a_country_derives_the_region_registration_would_derive(self):
        self.client.post(
            self.url,
            {
                "certificate_name": "Ada Lovelace",
                "country": "Germany",
                "registration_role": "data_engineer",
            },
        )

        self.member.refresh_from_db()
        self.assertEqual(_profile_of(self.member).country, "Germany")
        self.assertEqual(_profile_of(self.member).region, "Europe")

    def test_saving_the_three_core_fields_completes_the_checklist_item(self):
        response = self.client.post(
            self.url,
            {
                "certificate_name": "Ada Lovelace",
                "country": "United Kingdom",
                "registration_role": "data_engineer",
            },
        )

        self.assertRedirects(response, reverse("home"))
        self.member.refresh_from_db()
        self.assertEqual(_profile_of(self.member).certificate_name, "Ada Lovelace")
        self.assertEqual(_profile_of(self.member).country, "United Kingdom")
        self.assertEqual(_profile_of(self.member).registration_role, "data_engineer")

        body = self.client.get(reverse("home")).content.decode()
        # The row stays on the checklist; it is marked done and offers no action.
        self.assertIn("Tell us about you", body)
        self.assertNotIn("Add your details", body)

    def test_an_empty_submission_is_refused_and_writes_nothing(self):
        # The learner profile's name, country and role are required now
        # (courses/services/learner_profile_gate.py); "Skip for now" is the
        # way past the page without them.
        response = self.client.post(self.url, {})

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors)
        self.member.refresh_from_db()
        profile = _profile_of(self.member)
        self.assertEqual((profile.certificate_name if profile else None) or "", "")

    def test_account_settings_keeps_what_onboarding_collected(self):
        """The two surfaces share one model; saving one must not blank the other."""

        self.client.post(
            self.url,
            {
                "certificate_name": "Ada Lovelace",
                "country": "United Kingdom",
                "registration_role": "data_engineer",
            },
        )
        self.member.refresh_from_db()

        settings_page = self.client.get(reverse("account_settings")).content.decode()
        self.assertIn('id="id_country"', settings_page)
        self.assertIn('id="id_registration_role"', settings_page)

        profile = _profile_of(self.member)
        self.client.post(
            reverse("account_settings"),
            {
                "certificate_name": profile.certificate_name,
                "country": profile.country,
                "registration_role": profile.registration_role,
                "github_url": "",
                "linkedin_url": "",
                "personal_website_url": "",
                "about_me": "",
                "preferred_timezone": "",
            },
        )

        self.member.refresh_from_db()
        self.assertEqual(_profile_of(self.member).country, "United Kingdom")
        self.assertEqual(_profile_of(self.member).registration_role, "data_engineer")

    def test_warm_member_home_cache_and_sql_budget(self):
        """Signed-in warm GET / stays within tight SQL and cache-op budgets."""
        from django.test import override_settings

        from test_support.cache_calls import count_cache_calls

        with override_settings(
            ANONYMOUS_PAGE_CACHE_ENABLED=True,
            CACHES={
                "default": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                    "LOCATION": "member-warm-def",
                },
                "anonymous_pages": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                    "LOCATION": "member-warm-anon",
                },
            },
        ):
            self.client.force_login(self.member)
            self.client.get(reverse("home"))
            with self.assertNumQueries(0), count_cache_calls() as cc:
                response = self.client.get(reverse("home"))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(cc.calls, ["default.get_many"], cc)

            from courses.services.member_home_cache import forget_member_home

            forget_member_home(self.member.pk)
            with self.assertNumQueries(1), count_cache_calls() as miss_cc:
                miss_response = self.client.get(reverse("home"))
            self.assertEqual(miss_response.status_code, 200)
            default_get_many = [c for c in miss_cc.calls if c == "default.get_many"]
            self.assertEqual(len(default_get_many), 1, miss_cc)

    def test_unconfirmed_registration_preserves_email_and_resend_token(self):
        """Unconfirmed registrations keep email_normalized and a valid resend token."""
        import re

        from courses.models.cohort import CourseRegistration
        from courses.registration_confirmation import managed_registration

        family = make_family("unconfirmed-course", "Unconfirmed Course")
        cohort = make_cohort(family, 2026)
        Enrollment.objects.create(student=self.member, course=cohort)
        campaign = RegistrationCampaign.objects.create(
            slug="unconfirmed-member-home-test",
            title="Unconfirmed Course",
            current_course=cohort,
        )
        reg = CourseRegistration.objects.create(
            campaign=campaign,
            course=cohort,
            user=self.member,
            email=self.member.email,
            email_normalized=self.member.email,
            email_confirmed=False,
        )

        self.client.force_login(self.member)
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn(f"{self.member.email} — Unconfirmed", body)

        match = re.search(r'<input type="hidden" name="token" value="([^"]+)">', body)
        assert match is not None, "Expected confirmation management token in rendered home"
        resolved = managed_registration(CourseRegistration, match.group(1))
        assert resolved is not None
        self.assertEqual(resolved.pk, reg.pk)
        self.assertEqual(resolved.email_normalized, self.member.email)

    def test_warm_learner_state_with_registrations_uses_zero_join_loader(self):
        """When warm learner_state has registrations, member_home loads them without JOINs."""
        from django.test import RequestFactory, override_settings

        from core.request_cache import READ_PATH_MEMO_KEY, bind_request_memo, reset_request_memo
        from courses.models.cohort import CourseRegistration
        from courses.services.learner_state import get_learner_state
        from courses.services.member_home import member_home_context
        from courses.services.member_home_cache import forget_member_home

        family = make_family("warm-reg-course", "Warm Reg Course")
        cohort = make_cohort(family, 2026)
        Enrollment.objects.create(student=self.member, course=cohort)
        campaign = RegistrationCampaign.objects.create(
            slug="warm-reg-campaign",
            title="Warm Reg Course",
            current_course=cohort,
        )
        CourseRegistration.objects.create(
            campaign=campaign,
            course=cohort,
            user=self.member,
            email=self.member.email,
            email_normalized=self.member.email,
            email_confirmed=True,
        )

        with override_settings(
            ANONYMOUS_PAGE_CACHE_ENABLED=True,
            CACHES={
                "default": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                    "LOCATION": "member-warm-reg-def",
                },
                "anonymous_pages": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                    "LOCATION": "member-warm-reg-anon",
                },
            },
        ):
            token = bind_request_memo()
            try:
                from core.request_cache import current_memo

                memo = current_memo()
                assert memo is not None
                memo[READ_PATH_MEMO_KEY] = "/courses/warm-reg-course"
                self.assertIsNotNone(get_learner_state(self.member))
            finally:
                reset_request_memo(token)

            from courses.services.member_home import upcoming_events

            upcoming_events()
            forget_member_home(self.member.pk)
            req = RequestFactory().get("/")
            req.user = self.member
            token = bind_request_memo("/")
            try:
                with self.assertNumQueries(7):
                    # 5 cold _build_public_catalogue + 1 reg_branch (0 JOINs) + 1 profile
                    ctx = member_home_context(req)
            finally:
                reset_request_memo(token)
            self.assertEqual(len(ctx["active_cards"]), 1)
            # Second miss on the same worker reuses the process-local TieredTTLCache for catalogue.
            forget_member_home(self.member.pk)
            token = bind_request_memo("/")
            try:
                with self.assertNumQueries(2):
                    ctx2 = member_home_context(req)
            finally:
                reset_request_memo(token)
            self.assertEqual(len(ctx2["active_cards"]), 1)

    def test_generation_retained_catalogue_skips_second_get_many_after_l1_expiry(self):
        from django.test import RequestFactory

        from core import navigation, site_settings
        from core.request_cache import bind_request_memo, reset_request_memo
        from courses.services.member_home import (
            _PUBLIC_CATALOGUE_CACHE,
            _public_home_catalogue,
            member_home_context,
            upcoming_events,
        )
        from courses.services.member_home_cache import forget_member_home
        from events.queries import _UPCOMING_LINKS_CACHE
        from test_support.cache_calls import count_cache_calls

        with override_settings(
            ANONYMOUS_PAGE_CACHE_ENABLED=True,
            CACHES={
                "default": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                    "LOCATION": "member-gen-retain-def",
                },
                "anonymous_pages": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                    "LOCATION": "member-gen-retain-anon",
                },
            },
        ):
            _PUBLIC_CATALOGUE_CACHE.clear()
            _UPCOMING_LINKS_CACHE.clear()
            _PUBLIC_CATALOGUE_CACHE._shared.ensure_generation()
            _UPCOMING_LINKS_CACHE._shared.ensure_generation()
            _public_home_catalogue()
            upcoming_events()
            site_settings.public_announcement()
            navigation.public_primary_navigation()

            req = RequestFactory().get("/")
            req.user = self.member
            # Seed structure generation once before testing an idle worker's miss.
            seed_token = bind_request_memo("/")
            try:
                member_home_context(req)
            finally:
                reset_request_memo(seed_token)

            # Simulate >30s idle worker: L1 _entries expired while generation-stamped
            # copies remain in memory.
            with _PUBLIC_CATALOGUE_CACHE._lock:
                _PUBLIC_CATALOGUE_CACHE._entries.clear()
            with _UPCOMING_LINKS_CACHE._lock:
                _UPCOMING_LINKS_CACHE._entries.clear()
            site_settings._ANNOUNCEMENT_CACHE.clear()
            navigation._NAVIGATION_CACHE.clear()

            forget_member_home(self.member.pk)
            token = bind_request_memo("/")
            try:
                with count_cache_calls() as calls:
                    ctx = member_home_context(req)
            finally:
                reset_request_memo(token)
            self.assertEqual(calls.calls, ["default.get_many", "default.set"], calls)
            self.assertIn("member_home_state", ctx)

            # A structure write bumps the shared generation and forces a fresh read.
            added_family = make_family("gen-bump-family", "Gen Bump Family")
            make_cohort(added_family, 2027, start_date=date(2027, 2, 1))
            forget_member_home(self.member.pk)
            token = bind_request_memo("/")
            try:
                ctx_after = member_home_context(req)
            finally:
                reset_request_memo(token)
            self.assertIn(
                "Gen Bump Family",
                [card.title for card in ctx_after["discover_cards"]],
            )

    def test_deferred_get_many_skips_unpickling_learner_state_on_hit_and_loads_on_miss(self):
        import pickle
        from typing import Any, cast
        from unittest import mock

        from django.test import RequestFactory

        from core.cache_backends import FailOpenRedisCache
        from core.request_cache import READ_PATH_MEMO_KEY, bind_request_memo, reset_request_memo
        from courses.services import learner_state as ls
        from courses.services import member_home_cache
        from courses.services.member_home import member_home_context

        backend = FailOpenRedisCache("redis://127.0.0.1:1", {})
        store: dict[str, bytes] = {}
        loads_keys: list[str] = []

        def fake_mget(namespaced):
            return [store.get(k) for k in namespaced]

        def fake_set(key, value, timeout=None, version=None):
            del timeout
            ns = backend.make_and_validate_key(key, version=version)
            store[ns] = pickle.dumps(value, pickle.HIGHEST_PROTOCOL)

        def fake_get(key, default=None, version=None):
            ns = backend.make_and_validate_key(key, version=version)
            raw = store.get(ns)
            return default if raw is None else pickle.loads(raw)

        def fake_add(key, value, timeout=None, version=None):
            del timeout
            ns = backend.make_and_validate_key(key, version=version)
            if ns in store:
                return False
            store[ns] = pickle.dumps(value, pickle.HIGHEST_PROTOCOL)
            return True

        def fake_delete(key, version=None):
            ns = backend.make_and_validate_key(key, version=version)
            return store.pop(ns, None) is not None

        class TrackingSerializer:
            @staticmethod
            def dumps(obj):
                return pickle.dumps(obj, pickle.HIGHEST_PROTOCOL)

            @staticmethod
            def loads(blob):
                val = pickle.loads(blob)
                if isinstance(val, dict) and isinstance(val.get("state"), ls.LearnerState):
                    loads_keys.append("learner_state")
                return val

        fake_client = mock.Mock()
        fake_client.mget.side_effect = fake_mget

        with (
            override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True),
            mock.patch.object(cast(Any, backend)._cache, "get_client", return_value=fake_client),
            mock.patch.object(cast(Any, backend)._cache, "_serializer", TrackingSerializer),
            mock.patch.object(backend, "set", side_effect=fake_set),
            mock.patch.object(backend, "get", side_effect=fake_get),
            mock.patch.object(backend, "add", side_effect=fake_add),
            mock.patch.object(backend, "delete", side_effect=fake_delete),
            mock.patch.object(member_home_cache, "_backend", return_value=backend),
            mock.patch.object(ls, "_backend", return_value=backend),
        ):
            # Seed a warm LearnerState entry in the fake Redis store.
            token = bind_request_memo()
            try:
                from core.request_cache import current_memo

                memo = current_memo()
                assert memo is not None
                memo[READ_PATH_MEMO_KEY] = "/courses/test"
                self.assertIsNotNone(ls.get_learner_state(self.member))
            finally:
                reset_request_memo(token)

            req = RequestFactory().get("/")
            req.user = self.member

            # Miss unpickles LearnerState once so member_home reuses it.
            loads_keys.clear()
            token = bind_request_memo("/")
            try:
                member_home_context(req)
            finally:
                reset_request_memo(token)
            self.assertEqual(loads_keys, ["learner_state"])

            # Hit fetches in 1 MGET without unpickling the LearnerState blob at all.
            loads_keys.clear()
            token = bind_request_memo("/")
            try:
                member_home_context(req)
            finally:
                reset_request_memo(token)
            self.assertEqual(loads_keys, [])

    def test_staff_member_home_hit_runs_one_studio_navigation_query(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from accounts.studio_roles import set_single_studio_role

        staff = _member("staff-home-budget@example.invalid")
        staff.is_staff = True
        staff.save(update_fields=["is_staff"])
        set_single_studio_role(staff, "site_admin")

        self.client.force_login(staff)
        first = self.client.get(reverse("home"))
        self.assertEqual(first.status_code, 200)

        with CaptureQueriesContext(connection) as captured:
            second = self.client.get(reverse("home"))
        self.assertEqual(second.status_code, 200)
        sql = [q["sql"] for q in captured.captured_queries]
        studio_sql = [s for s in sql if '"auth_permission"' in s or '"auth_group"' in s]
        # Studio navigation collapses 5 permission/group queries into 1 combined Exists query.
        self.assertEqual(len(studio_sql), 1, studio_sql)
        self.assertLessEqual(len(sql), 4, sql)


class HomeSessionAuthCacheTests(TestCase):
    """Zero-SQL Redis session+auth hydration and rolling/field-scoped cache safety on GET /."""

    def setUp(self):
        from core.home_auth_cache import clear_home_auth_local_state
        from core.ttl_cache import clear_all_ttl_caches

        clear_home_auth_local_state()
        clear_all_ttl_caches()
        self.member = _member("home-auth-member@example.invalid")
        self.family = make_family("auth-cache-zoomcamp", "Auth Cache Zoomcamp")
        self.cohort = make_cohort(
            self.family,
            2026,
            start_date=date(2026, 1, 6),
            homework_count=2,
        )
        Homework.objects.filter(course=self.cohort).update(
            state=HomeworkState.OPEN.value,
            due_date=timezone.now() + timedelta(days=3),
        )
        self.enrollment = Enrollment.objects.create(student=self.member, course=self.cohort)

    def _cache_settings(self, suffix: str):
        return override_settings(
            ANONYMOUS_PAGE_CACHE_ENABLED=True,
            CACHES={
                "default": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                    "LOCATION": f"home-auth-def-{suffix}",
                },
                "anonymous_pages": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                    "LOCATION": f"home-auth-anon-{suffix}",
                },
            },
        )

    def test_warm_signed_in_home_runs_zero_sql_even_on_fresh_worker(self):
        from core.home_auth_cache import clear_home_auth_local_state
        from test_support.cache_calls import count_cache_calls

        with self._cache_settings("fresh-worker"):
            self.client.force_login(self.member)
            first = self.client.get(reverse("home"))
            self.assertEqual(first.status_code, 200)
            self.assertIn("Auth Cache Zoomcamp", first.content.decode())

            # Simulate another Gunicorn worker with an empty process-local session->user hint map.
            clear_home_auth_local_state()
            with self.assertNumQueries(0), count_cache_calls() as unhinted_cc:
                second = self.client.get(reverse("home"))
            self.assertEqual(second.status_code, 200)
            self.assertIn("Auth Cache Zoomcamp", second.content.decode())
            self.assertEqual(unhinted_cc.calls, ["default.get", "default.get_many"], unhinted_cc)

            # Subsequent hit on the now-hinted worker coalesces everything into 1 MGET.
            with self.assertNumQueries(0), count_cache_calls() as hinted_cc:
                third = self.client.get(reverse("home"))
            self.assertEqual(third.status_code, 200)
            self.assertEqual(hinted_cc.calls, ["default.get_many"], hinted_cc)

    def test_password_login_redirect_prewarms_member_context_without_session_data(self):
        from collections.abc import Callable
        from typing import cast
        from unittest.mock import patch

        from django.contrib.auth import login, logout
        from django.contrib.auth.middleware import AuthenticationMiddleware
        from django.contrib.sessions.middleware import SessionMiddleware
        from django.core.cache import caches
        from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
        from django.test import RequestFactory

        from core.home_auth_cache import (
            HomeAuthLifecycleMiddleware,
            _session_cache_key,
            prewarm_home_for_redirect,
        )

        def finish_login(request):
            self.assertFalse(request.user.is_authenticated)
            login(request, self.member, backend="accounts.backends.DurableAccountBackend")
            return HttpResponseRedirect("/")

        authenticated = cast(
            Callable[[HttpRequest], HttpResponse], AuthenticationMiddleware(finish_login)
        )
        with_session = cast(Callable[[HttpRequest], HttpResponse], SessionMiddleware(authenticated))
        middleware = HomeAuthLifecycleMiddleware(with_session)
        with (
            self._cache_settings("fresh-login-redirect"),
            override_settings(ENVIRONMENT="production"),
            patch("core.home_auth_cache._submit_production_prewarm") as prewarm,
        ):
            request = RequestFactory().post("/accounts/login/")
            response = middleware(request)
            self.assertEqual(response.status_code, 302)
            prewarm.assert_called_once()
            warmed = prewarm.call_args.kwargs
            self.assertEqual(warmed["user_id"], self.member.pk)
            self.assertIsNone(warmed["session_key"])
            self.assertIsNone(warmed["session_data"])
            self.assertIsNone(warmed["expire_ts"])

            old_key = response.cookies["sessionid"].value
            logout(request)
            self.assertTrue(prewarm_home_for_redirect(**warmed))
            self.assertIsNone(caches["default"].get(_session_cache_key(old_key)))

    def test_staff_warm_home_reuses_studio_flags_with_zero_sql_and_invalidates_on_role_change(self):
        from accounts.studio_roles import set_single_studio_role

        with self._cache_settings("staff-studio"):
            staff = _member("home-auth-staff@example.invalid")
            staff.is_staff = True
            staff.save(update_fields=["is_staff"])
            set_single_studio_role(staff, "site_admin")

            self.client.force_login(staff)
            first = self.client.get(reverse("home"))
            self.assertEqual(first.status_code, 200)
            self.assertIn("/studio", first.content.decode())

            with self.assertNumQueries(0):
                second = self.client.get(reverse("home"))
            self.assertEqual(second.status_code, 200)
            self.assertIn("/studio", second.content.decode())

            # Revoking Studio group membership bumps user_gen via m2m_changed.
            staff.groups.clear()
            after = self.client.get(reverse("home"))
            self.assertEqual(after.status_code, 200)
            self.assertNotIn('href="/studio"', after.content.decode())

    def test_dismissal_queryset_update_and_welcome_post_invalidate_cached_auth(self):
        with self._cache_settings("dismiss-welcome"):
            fresh = _member("home-auth-onboarding@example.invalid")
            self.client.force_login(fresh)
            initial = self.client.get(reverse("home")).content.decode()
            self.assertIn("Join Slack", initial)
            self.assertIn("Add your details", initial)

            with self.assertNumQueries(0):
                self.client.get(reverse("home"))

            # POST /accounts/home/dismiss/ uses QuerySet.update() (no post_save signal).
            dismiss_resp = self.client.post(
                reverse("dismiss_home_item"),
                {"key": "getting_started_skip_slack"},
            )
            self.assertEqual(dismiss_resp.status_code, 302)
            after_dismiss = self.client.get(reverse("home")).content.decode()
            fresh.refresh_from_db()
            self.assertEqual(fresh.home_dismissals, {"getting_started_skip_slack": True})
            self.assertNotIn('value="getting_started_skip_slack"', after_dismiss)

            with self.assertNumQueries(0):
                self.client.get(reverse("home"))

            welcome_resp = self.client.post(
                reverse("account_welcome"),
                {
                    "certificate_name": "Grace Hopper",
                    "country": "United States",
                    "registration_role": "data_engineer",
                },
            )
            self.assertEqual(welcome_resp.status_code, 302)
            after_welcome = self.client.get(reverse("home")).content.decode()
            self.assertNotIn("Add your details", after_welcome)

    def test_security_invalidations_password_deactivation_quarantine_flash_and_logout(self):
        from django.contrib.messages.storage.base import Message
        from django.contrib.messages.storage.session import SessionStorage

        from accounts_ext.models import IdentityState
        from core.home_auth_cache import _backend as auth_backend
        from core.home_auth_cache import _session_cache_key

        with self._cache_settings("security"):
            # 1. Password change invalidates session auth hash + user_gen.
            self.client.force_login(self.member)
            self.assertEqual(self.client.get(reverse("home")).status_code, 200)
            with self.assertNumQueries(0):
                cached_body = self.client.get(reverse("home")).content.decode()
                self.assertIn("Auth Cache Zoomcamp", cached_body)
            self.member.set_password("new-rotated-password-123!")
            self.member.save()
            logged_out_body = self.client.get(reverse("home")).content.decode()
            self.assertNotIn("Your courses", logged_out_body)

            # 2. Deactivation (is_active=False) immediately blocks cached auth hydration.
            active_member = _member("home-auth-active@example.invalid")
            Enrollment.objects.create(student=active_member, course=self.cohort)
            self.client.force_login(active_member)
            self.client.get(reverse("home"))
            with self.assertNumQueries(0):
                self.assertIn("Your courses", self.client.get(reverse("home")).content.decode())
            active_member.is_active = False
            active_member.save(update_fields=["is_active"])
            self.assertNotIn("Your courses", self.client.get(reverse("home")).content.decode())

            # 3. Identity quarantine immediately blocks cached auth hydration.
            q_member = _member("home-auth-quarantine@example.invalid")
            Enrollment.objects.create(student=q_member, course=self.cohort)
            self.client.force_login(q_member)
            self.client.get(reverse("home"))
            with self.assertNumQueries(0):
                self.assertIn("Your courses", self.client.get(reverse("home")).content.decode())
            IdentityState.objects.update_or_create(
                user=q_member,
                defaults={"identity_state": IdentityState.States.QUARANTINED},
            )
            self.assertNotIn("Your courses", self.client.get(reverse("home")).content.decode())

            # 4. Unconsumed session-stored flash messages are never cached over.
            flash_member = _member("home-auth-flash@example.invalid")
            self.client.force_login(flash_member)
            session = self.client.session
            storage = SessionStorage(type("Req", (), {"session": session})())
            session[SessionStorage.session_key] = storage.serialize_messages([Message(20, "Saved")])
            session.save()
            flash_key = session.session_key
            assert flash_key is not None
            self.client.get(reverse("home"))
            self.assertIsNone(auth_backend().get(_session_cache_key(flash_key)))

            # 5. Logout revokes cached session even if cookie is replayed.
            logout_member = _member("home-auth-logout@example.invalid")
            Enrollment.objects.create(student=logout_member, course=self.cohort)
            self.client.force_login(logout_member)
            old_cookie = self.client.cookies["sessionid"].value
            self.client.get(reverse("home"))
            with self.assertNumQueries(0):
                self.assertIn("Your courses", self.client.get(reverse("home")).content.decode())
            self.client.logout()
            self.client.cookies["sessionid"] = old_cookie
            self.assertNotIn("Your courses", self.client.get(reverse("home")).content.decode())

    def test_rw_pin_cookie_bypasses_until_prewarm_vouches_for_exact_lsn(self):
        from unittest.mock import patch

        from core.db_router import READ_YOUR_OWN_WRITES_COOKIE
        from core.home_auth_cache import prewarm_home_for_redirect

        with self._cache_settings("rw-lsn"):
            self.client.force_login(self.member)
            self.client.get(reverse("home"))
            with self.assertNumQueries(0):
                self.client.get(reverse("home"))

            # A fresh _dtc_rw LSN pin bypasses the pre-write cached auth snapshot.
            self.client.cookies[READ_YOUR_OWN_WRITES_COOKIE] = "0-1234ABCD"
            with self.assertNumQueries(2):
                # 1 django_session + 1 accounts_user (member_home_cache itself hits)
                pinned_resp = self.client.get(reverse("home"))
            self.assertEqual(pinned_resp.status_code, 200)

            # Once prewarm_home_for_redirect vouches for that exact LSN, landing GET / runs 0 SQL.
            session = self.client.session
            ok = prewarm_home_for_redirect(
                user_id=self.member.pk,
                session_key=session.session_key,
                session_data=dict(session),
                expire_ts=session.get_expiry_date().timestamp(),
                rw_cookie="0-1234ABCD",
            )
            self.assertTrue(ok)
            with (
                self.assertNumQueries(0),
                patch("core.context_processors.router.db_for_read") as choose_read_alias,
            ):
                warm_pinned = self.client.get(reverse("home"))
            self.assertEqual(warm_pinned.status_code, 200)
            choose_read_alias.assert_not_called()

            # A newer LSN pin still bypasses the snapshot vouching for the older LSN.
            self.client.cookies[READ_YOUR_OWN_WRITES_COOKIE] = "0-9999FFFF"
            with self.assertNumQueries(2):
                newer_pinned = self.client.get(reverse("home"))
            self.assertEqual(newer_pinned.status_code, 200)

    def test_rolling_ttl_survives_top_of_hour_and_unwatched_structure_writes(self):
        from datetime import UTC, datetime
        from unittest.mock import patch

        from courses.models import SharedCurriculum, SharedLesson, SharedModule

        curriculum = SharedCurriculum.objects.create(
            course=self.family,
            parser_version="test",
        )
        module = SharedModule.objects.create(
            curriculum=curriculum,
            position=0,
            slug="01-mod",
            title="Mod 1",
        )
        lesson = SharedLesson.objects.create(
            module=module,
            position=0,
            slug="01-les",
            title="Lesson 1",
        )

        with self._cache_settings("rolling-and-fields"):
            self.client.force_login(self.member)
            t0 = datetime(2026, 12, 14, 6, 58, 0, tzinfo=UTC)
            t_cross_hour = datetime(2026, 12, 14, 7, 2, 0, tzinfo=UTC)

            with (
                patch("django.utils.timezone.now", return_value=t0),
                patch("django.core.cache.backends.locmem.time.time", return_value=t0.timestamp()),
                patch("core.home_auth_cache.time.time", return_value=t0.timestamp()),
            ):
                self.client.get(reverse("home"))

            # 4 minutes later across the :00 UTC boundary stays a 0-SQL hit (no hourly cliff).
            with (
                patch("django.utils.timezone.now", return_value=t_cross_hour),
                patch(
                    "django.core.cache.backends.locmem.time.time",
                    return_value=t_cross_hour.timestamp(),
                ),
                self.assertLogs("courses.services.member_home_cache", "INFO") as cross_logs,
                self.assertNumQueries(0),
            ):
                self.client.get(reverse("home"))
            self.assertEqual(
                [getattr(r, "member_home_cache", None) for r in cross_logs.records],
                ["hit"],
            )

            # Unwatched update_fields on Homework and SharedLesson keep member_home warm.
            hw = Homework.objects.filter(course=self.cohort).earliest("id")
            with self.captureOnCommitCallbacks(execute=True):
                hw.description = "Updated markdown copy"
                hw.save(update_fields=["description"])
                lesson.title = "Renamed lesson title not displayed on home"
                lesson.save(update_fields=["title"])

            with (
                patch("django.utils.timezone.now", return_value=t_cross_hour),
                patch(
                    "django.core.cache.backends.locmem.time.time",
                    return_value=t_cross_hour.timestamp(),
                ),
                self.assertLogs("courses.services.member_home_cache", "INFO") as unwatched_logs,
                self.assertNumQueries(0),
            ):
                self.client.get(reverse("home"))
            self.assertEqual(
                [getattr(r, "member_home_cache", None) for r in unwatched_logs.records],
                ["hit"],
            )

            # Watched update_fields on Cohort/Homework invalidates structure generation immediately.
            with self.captureOnCommitCallbacks(execute=True):
                self.cohort.title = "Watched Cohort Title Update"
                self.cohort.save(update_fields=["title"])
            with (
                patch("django.utils.timezone.now", return_value=t_cross_hour),
                patch(
                    "django.core.cache.backends.locmem.time.time",
                    return_value=t_cross_hour.timestamp(),
                ),
                self.assertLogs("courses.services.member_home_cache", "INFO") as watched_logs,
            ):
                body = self.client.get(reverse("home")).content.decode()
            self.assertEqual(
                [getattr(r, "member_home_cache", None) for r in watched_logs.records],
                ["miss"],
            )
            self.assertIn("Watched Cohort Title Update", body)

            # > 1 hour after the rebuild retires the entry via rolling built_at age.
            t_after_rebuild = t_cross_hour + timedelta(hours=1, seconds=1)
            with (
                patch("django.utils.timezone.now", return_value=t_after_rebuild),
                patch(
                    "django.core.cache.backends.locmem.time.time",
                    return_value=t_after_rebuild.timestamp(),
                ),
                self.assertLogs("courses.services.member_home_cache", "INFO") as retired_logs,
            ):
                self.client.get(reverse("home"))
            self.assertEqual(
                [getattr(r, "member_home_cache", None) for r in retired_logs.records],
                ["miss"],
            )

    def test_warm_signed_in_settings_page_skips_the_session_and_user_reads(self):
        """GET /accounts/settings/ reuses the auth snapshot and pays only its section reads."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        settings_url = reverse("account_settings")
        with self._cache_settings("settings-page"):
            self.client.force_login(self.member)
            # The cold read renders the page and stores the snapshot afterwards.
            first = self.client.get(settings_url)
            self.assertEqual(first.status_code, 200)
            self.assertIn("Auth Cache Zoomcamp 2026", first.content.decode())

            # The warm read batches four sections in two statements:
            # enrollments, sign-in methods, registrations and downloads.  No
            # django_session or accounts_user statement anywhere.
            with CaptureQueriesContext(connection) as warm:
                second = self.client.get(settings_url)
            self.assertEqual(second.status_code, 200)
            self.assertIn("Auth Cache Zoomcamp 2026", second.content.decode())
            warm_sql = [q["sql"] for q in warm.captured_queries]
            self.assertEqual(len(warm_sql), 2, warm_sql)
            for table in ("django_session", "accounts_user", "courses_learnerprofile"):
                self.assertFalse(any(table in sql for sql in warm_sql), warm_sql)

            # Another worker with no process-local hint map still hydrates.
            from core.home_auth_cache import clear_home_auth_local_state

            clear_home_auth_local_state()
            with CaptureQueriesContext(connection) as unhinted:
                third = self.client.get(settings_url)
            self.assertEqual(third.status_code, 200)
            self.assertEqual(len(unhinted.captured_queries), 2, unhinted.captured_queries)

    def test_settings_profile_post_invalidates_the_cached_auth_snapshot(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        settings_url = reverse("account_settings")
        with self._cache_settings("settings-post"):
            self.client.force_login(self.member)
            self.client.get(settings_url)
            with CaptureQueriesContext(connection) as warm:
                self.assertEqual(self.client.get(settings_url).status_code, 200)
            self.assertEqual(len(warm.captured_queries), 2, warm.captured_queries)

            # The profile POST writes the user and learner-profile rows; the
            # write watcher bumps the user generation, so the redirected read
            # resolves auth live and shows the saved values, never the stale
            # snapshot's.
            post = self.client.post(
                settings_url,
                {
                    "certificate_name": "Grace Hopper",
                    "preferred_timezone": "Europe/Berlin",
                },
            )
            self.assertEqual(post.status_code, 302)
            self.assertEqual(post.headers["Location"], settings_url)
            self.member.refresh_from_db()
            self.assertEqual(self.member.preferred_timezone, "Europe/Berlin")
            followed = self.client.get(settings_url)
            self.assertEqual(followed.status_code, 200)
            self.assertContains(followed, "Grace Hopper")
            self.assertContains(
                followed,
                '<option value="Europe/Berlin" selected>',
            )

            # The re-stored snapshot serves the saved state from then on.
            with CaptureQueriesContext(connection) as rewarmed:
                again = self.client.get(settings_url)
            self.assertEqual(again.status_code, 200)
            self.assertContains(again, "Grace Hopper")
            self.assertEqual(len(rewarmed.captured_queries), 2, rewarmed.captured_queries)

    def test_settings_logout_replay_and_deactivation_block_cached_auth(self):
        """A deleted or deactivated session can never replay the settings snapshot."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        settings_url = reverse("account_settings")

        def warm_settings_from_cache():
            # The warm read hydrates auth from the snapshot: no django_session
            # statement anywhere, proving the cached path was actually serving.
            with CaptureQueriesContext(connection) as warm:
                response = self.client.get(settings_url)
            warm_sql = [q["sql"] for q in warm.captured_queries]
            self.assertFalse(any("django_session" in sql for sql in warm_sql), warm_sql)
            return response

        with self._cache_settings("settings-replay"):
            # 1. Deleted session replay after logout: the cookie value survives
            # on the attacker's side, but its session row is flushed on logout,
            # so replaying it against /accounts/settings/ must redirect to
            # login instead of rehydrating the stored snapshot.
            self.client.force_login(self.member)
            first = self.client.get(settings_url)
            self.assertEqual(first.status_code, 200)
            self.assertIn("Auth Cache Zoomcamp 2026", first.content.decode())
            self.assertIn(
                "Auth Cache Zoomcamp 2026",
                warm_settings_from_cache().content.decode(),
            )
            old_cookie = self.client.cookies["sessionid"].value
            self.client.logout()
            self.client.cookies["sessionid"] = old_cookie
            replay = self.client.get(settings_url)
            self.assertIn(reverse("login"), replay.headers["Location"])

            # 2. Account deactivation: is_active=False blocks the stored
            # snapshot immediately (before its 300s TTL), so the settings page
            # redirects to login even though a warm snapshot was just serving.
            active_member = _member("settings-auth-active@example.invalid")
            Enrollment.objects.create(student=active_member, course=self.cohort)
            self.client.force_login(active_member)
            self.client.get(settings_url)
            self.assertIn(
                "Auth Cache Zoomcamp 2026",
                warm_settings_from_cache().content.decode(),
            )
            active_member.is_active = False
            active_member.save(update_fields=["is_active"])
            deactivated = self.client.get(settings_url)
            self.assertIn(reverse("login"), deactivated.headers["Location"])

    def _open_qna_room(self, suffix: str):
        """One published event with its own OPEN Q&A room, unique per call."""

        import uuid

        from event_qna import services
        from event_qna.models import EventQnaSession
        from events.identity import create_event_identity
        from test_support.event_pictures import TEST_EVENT_DESCRIPTION, TEST_EVENT_PICTURE

        event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            description=TEST_EVENT_DESCRIPTION,
            event_type="webinar",
            speakers=[("synthetic-speaker", "Synthetic Speaker")],
            title="Auth cache Q&A poll event",
            source_repository="DataTalksClub/events",
            source_revision=uuid.uuid4().hex,
            source_key=f"auth-cache-qna-{suffix}-{uuid.uuid4().hex[:8]}",
        )
        services.transition_session(event.content_id, EventQnaSession.State.OPEN)
        return event

    def _signed_poll_client(self, event, member, token):
        from django.test import Client

        from event_qna import security

        client = Client()
        client.force_login(member)
        client.cookies[security.PARTICIPANT_COOKIE] = token
        return client

    def test_warm_signed_qna_poll_is_a_zero_sql_304(self):
        """A signed room poll reuses the auth snapshot: the 304 costs zero SQL.

        The room script re-polls every few seconds per viewer; the session and
        user reads that every signed poll used to pay dominate that stream.
        """

        from django.core.cache import caches
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from core.home_auth_cache import _session_cache_key, clear_home_auth_local_state
        from event_qna import security, services

        with self._cache_settings("qna-poll-warm"):
            event = self._open_qna_room("warm")
            api_url = f"{services.event_qna_path(event)}/api/questions/"
            participant, token = security.new_participant()
            client = self._signed_poll_client(event, self.member, token)

            # The first signed poll answers live and its 200 seeds the snapshot.
            first = client.get(api_url)
            self.assertEqual(first.status_code, 200)
            etag = first["ETag"]
            self.assertIsNotNone(
                caches["default"].get(_session_cache_key(client.cookies["sessionid"].value))
            )

            # The warm conditional poll is then zero SQL end to end.
            with CaptureQueriesContext(connection) as warm:
                cached = client.get(api_url, HTTP_IF_NONE_MATCH=etag)
            self.assertEqual(cached.status_code, 304)
            self.assertEqual(cached["ETag"], etag)
            self.assertEqual([q["sql"] for q in warm.captured_queries], [])

            # A fresh worker with an empty process-local hint map still hydrates.
            clear_home_auth_local_state()
            with CaptureQueriesContext(connection) as unhinted:
                again = client.get(api_url, HTTP_IF_NONE_MATCH=etag)
            self.assertEqual(again.status_code, 304)
            self.assertEqual([q["sql"] for q in unhinted.captured_queries], [])

    def test_cold_poll_snapshot_304_pays_only_the_room_read(self):
        """With the poll room snapshot expired, the signed 304 costs one read.

        The auth snapshot and the poll room snapshot are independent: a signed
        poll whose 4s room snapshot lapsed re-reads the event row but never
        re-pays django_session or accounts_user while the auth snapshot holds.
        """

        from django.core.cache import caches
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from event_qna import security, services

        with self._cache_settings("qna-poll-cold-state"):
            event = self._open_qna_room("cold-state")
            api_url = f"{services.event_qna_path(event)}/api/questions/"
            participant, token = security.new_participant()
            client = self._signed_poll_client(event, self.member, token)
            first = client.get(api_url)
            self.assertEqual(first.status_code, 200)
            etag = first["ETag"]

            # Expire only the short-TTL poll room snapshot; the auth snapshot stays.
            caches["default"].delete(services._poll_state_key(str(event.public_id)))

            with CaptureQueriesContext(connection) as warm:
                cached = client.get(api_url, HTTP_IF_NONE_MATCH=etag)
            self.assertEqual(cached.status_code, 304)
            self.assertEqual(cached["ETag"], etag)
            warm_sql = [q["sql"] for q in warm.captured_queries]
            self.assertEqual(len(warm_sql), 1, warm_sql)
            self.assertIn("events_event", warm_sql[0])
            for table in ("django_session", "accounts_user"):
                self.assertFalse(any(table in sql for sql in warm_sql), warm_sql)

            caches["default"].delete(services._poll_full_key(etag))

            with CaptureQueriesContext(connection) as warm2:
                cached2 = client.get(api_url, HTTP_IF_NONE_MATCH=etag)
            self.assertEqual(cached2.status_code, 304)
            self.assertEqual(cached2["ETag"], etag)
            warm2_sql = [q["sql"] for q in warm2.captured_queries]
            self.assertEqual(len(warm2_sql), 0, warm2_sql)

    def test_qna_poll_snapshot_never_replays_a_disabled_account_or_dead_session(self):
        """Deactivation and logout block the poll snapshot like the settings page."""

        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from event_qna import security, services

        with self._cache_settings("qna-replay"):
            event = self._open_qna_room("replay")
            api_url = f"{services.event_qna_path(event)}/api/questions/"
            participant, token = security.new_participant()
            client = self._signed_poll_client(event, self.member, token)
            first = client.get(api_url)
            self.assertEqual(first.status_code, 200)
            etag = first["ETag"]

            def warm_cached_poll():
                with CaptureQueriesContext(connection) as warm:
                    response = client.get(api_url, HTTP_IF_NONE_MATCH=etag)
                warm_sql = [q["sql"] for q in warm.captured_queries]
                self.assertFalse(any("django_session" in sql for sql in warm_sql), warm_sql)
                return response

            self.assertEqual(warm_cached_poll().status_code, 304)

            # Deactivation blocks the stored snapshot immediately: the poll
            # answers the same 304, but through the live anonymous path.
            self.member.is_active = False
            self.member.save(update_fields=["is_active"])
            with CaptureQueriesContext(connection) as live:
                after = client.get(api_url, HTTP_IF_NONE_MATCH=etag)
            self.assertEqual(after.status_code, 304)
            live_sql = [q["sql"] for q in live.captured_queries]
            self.assertTrue(any("django_session" in sql for sql in live_sql), live_sql)

            # A logged-out cookie replay can never hydrate either.
            old_cookie = client.cookies["sessionid"].value
            client.logout()
            client.cookies["sessionid"] = old_cookie
            with CaptureQueriesContext(connection) as replay:
                replayed = client.get(api_url)
            self.assertEqual(replayed.status_code, 200)
            replay_sql = [q["sql"] for q in replay.captured_queries]
            self.assertTrue(any("django_session" in sql for sql in replay_sql), replay_sql)

    def test_revoked_staff_rechecks_authority_on_a_warm_snapshot(self):
        import uuid

        from django.db import connection
        from django.test import Client, RequestFactory
        from django.test.utils import CaptureQueriesContext

        from accounts.studio_sessions import (
            create_staff_session,
            revoke_staff_session,
            session_reference,
        )
        from accounts.studio_test_support import make_studio_user
        from core.models import StaffSession
        from event_qna import security, services

        with self._cache_settings("qna-staff-revoke"):
            event = self._open_qna_room("staff")
            api_url = f"{services.event_qna_path(event)}/api/questions/"

            staff = make_studio_user(username="auth-cache-mod", roles=("event_operator",))
            client = Client()
            client.force_login(staff)
            store = client.session
            request = RequestFactory().get("/")
            request.session = store
            create_staff_session(user=staff, request=request)
            store.save()

            _, token = security.new_participant()
            client.cookies[security.PARTICIPANT_COOKIE] = token

            response = client.get(api_url)
            self.assertEqual(response.status_code, 200)
            moderator_etag = response["ETag"]

            revoked = revoke_staff_session(uuid.UUID(str(session_reference(request))), user=staff)
            self.assertTrue(revoked)

            with CaptureQueriesContext(connection) as ctx:
                conditional = client.get(api_url, HTTP_IF_NONE_MATCH=moderator_etag)
            self.assertEqual(conditional.status_code, 200)
            self.assertNotEqual(conditional["ETag"], moderator_etag)
            staff_table = StaffSession._meta.db_table
            self.assertTrue(
                any(staff_table in q["sql"] for q in ctx.captured_queries),
                "revoked staff session must be rechecked against the live table",
            )

            poll = client.get(api_url, HTTP_IF_NONE_MATCH=conditional["ETag"])
            self.assertEqual(poll.status_code, 304)
