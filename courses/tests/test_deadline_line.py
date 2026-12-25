"""How a learner reads a deadline: one form, one partial, the date they can act on.

The audit of 2026-12-17 found the same instant written five ways across the
learner pages, the peer-review deadline missing from the review list and the
project page, and a completed project with no link to its own results.  These
tests pin the form ("Tue 15 Dec 2026, 21:00", in the viewer's timezone) at
every site that was changed, the shared ``courses/_deadline.html`` partial and
the states of the peer-review deadline and the results link.
"""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.template import Context, Template
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from accounts.services.timezones import SCHEDULE_DATETIME_FORMAT
from courses.models import ProjectState, User
from courses.tests.project_eval_base import ProjectEvaluationTestBase
from courses.tests.project_eval_base import credentials as eval_credentials
from courses.tests.project_view_base import ProjectViewTestBase, credentials

SUBMISSION_DUE = datetime(2026, 12, 14, 20, 0, tzinfo=UTC)
PEER_REVIEW_DUE = datetime(2026, 12, 21, 20, 0, tzinfo=UTC)
# The same instants in Europe/Berlin (UTC+1 in December), in the schedule form.
SUBMISSION_DUE_BERLIN = "Mon 14 Dec 2026, 21:00 GMT+01:00"
PEER_REVIEW_DUE_BERLIN = "Mon 21 Dec 2026, 21:00 GMT+01:00"
# The long form the member home and the closed notice used to print.
LONG_FORM_MARKERS = ("December 2026 (", 'data-local-deadline="datetime"')

SETTINGS_LINK = 'href="/accounts/settings/#display-preferences-section"'


def _render(source: str, *, user=None, **context) -> str:
    request = RequestFactory().get("/")
    request.user = user or AnonymousUser()
    template = Template("{% load custom_filters %}" + source)
    return template.render(Context({"request": request, **context}))


class DeadlinePartialTests(TestCase):
    """``{% deadline %}`` draws ``courses/_deadline.html`` and nothing of the page."""

    def setUp(self):
        self.user = User.objects.create_user(
            username="berlin@example.invalid",
            email="berlin@example.invalid",
            preferred_timezone="Europe/Berlin",
        )

    def test_the_schedule_form_is_the_documented_one(self):
        self.assertEqual(
            SUBMISSION_DUE.strftime(SCHEDULE_DATETIME_FORMAT), "Mon 14 Dec 2026, 20:00"
        )

    def test_the_stamp_is_the_schedule_form_in_the_viewers_timezone(self):
        html = _render('{% deadline due "Due" %}', user=self.user, due=SUBMISSION_DUE)

        self.assertIn('<span class="deadline-stamp">Due <time', html)
        self.assertIn('datetime="2026-12-14T20:00:00+00:00"', html)
        self.assertIn('data-local-deadline="schedule"', html)
        self.assertIn(f">{SUBMISSION_DUE_BERLIN}<", html)
        self.assertIn('title="GMT+01:00 Europe/Berlin"', html)
        # No countdown and no note unless the page asks for them.
        self.assertNotIn("time-left", html)
        self.assertNotIn("timezone</", html)

    def test_an_anonymous_reader_gets_utc_until_the_browser_repaints(self):
        html = _render("{% deadline due %}", due=SUBMISSION_DUE)

        self.assertIn(">Mon 14 Dec 2026, 20:00 GMT+00:00<", html)
        self.assertIn('title="GMT+00:00 UTC"', html)

    def test_the_line_starts_and_ends_on_its_own_markup(self):
        """It sits inside sentences ("cohort · due …"), so it adds no stray text."""

        html = _render('{% deadline due "Due" %}', due=SUBMISSION_DUE)

        self.assertTrue(html.startswith('<span class="deadline-stamp">'), html[:60])
        self.assertTrue(html.rstrip().endswith("</time></span>"), html[-60:])

    def test_the_countdown_follows_the_stamp_so_the_separator_rule_matches(self):
        html = _render(
            '{% deadline due "Due" countdown=True inline=True past_tone="muted" %}',
            due=SUBMISSION_DUE,
        )

        self.assertIn(
            '</time></span> <span class="time-left time-left--inline" '
            'data-deadline="2026-12-14T20:00:00+00:00" data-past-tone="muted"></span>',
            html,
        )

    def test_a_scored_homework_drops_the_countdown(self):
        html = _render(
            '{% deadline due "Due" countdown=True done=scored %}', due=SUBMISSION_DUE, scored=True
        )

        self.assertNotIn("time-left", html)

    def test_the_stamp_class_can_be_the_pages_own(self):
        html = _render(
            '{% deadline due "due" stamp_class="rail-unit-due" countdown=True %}',
            due=SUBMISSION_DUE,
        )

        self.assertIn('<span class="rail-unit-due">due <time', html)
        self.assertIn('<span class="time-left" data-deadline=', html)

    def test_the_note_links_a_signed_in_learner_to_the_timezone_setting(self):
        html = _render(
            '{% deadline due "Due" note=True note_class="submission-meta-note" %}',
            user=self.user,
            due=SUBMISSION_DUE,
        )

        self.assertIn(
            '<span class="submission-meta-note" title="Deadlines are shown in your account '
            'timezone.">in your <a class="band-link" ' + SETTINGS_LINK + ">account timezone</a>"
            "</span>",
            html,
        )

    def test_the_note_alone_for_a_visitor_has_no_link(self):
        html = _render('{% deadline part="note" %}')

        self.assertEqual(
            html.strip(),
            '<span title="Deadlines are shown in your timezone.">in your timezone</span>',
        )

    def test_the_note_line_is_a_sentence_under_a_list_of_deadlines(self):
        signed_in = _render('{% deadline part="note_line" %}', user=self.user)
        anonymous = _render('{% deadline part="note_line" %}')

        self.assertIn('<p class="schedule-timezone-note"', signed_in)
        self.assertIn("Deadlines are shown in your <a", signed_in)
        self.assertIn(SETTINGS_LINK, signed_in)
        self.assertIn("Deadlines are shown in your timezone.", anonymous)
        self.assertNotIn("<a", anonymous)

    def test_the_tag_reads_nothing_else_from_the_page_context(self):
        """A page variable called ``label`` or ``note`` must not leak into the line."""

        html = _render(
            "{% deadline due %}", due=SUBMISSION_DUE, label="Leaked", note=True, countdown=True
        )

        self.assertNotIn("Leaked", html)
        self.assertNotIn("time-left", html)
        self.assertNotIn("timezone</", html)


class HandWrittenDeadlineLinesTests(SimpleTestCase):
    """The learner pages draw deadlines with the partial, not their own markup."""

    TEMPLATES = (
        "templates/core/_member_home_due_soon.html",
        "templates/core/_member_home_your_courses.html",
        "courses/templates/projects/project.html",
        "courses/templates/projects/eval.html",
        "courses/templates/homework/homework.html",
        "courses/templates/courses/module_homework.html",
        "courses/templates/courses/module.html",
        "courses/templates/courses/_module_rail.html",
        "courses/templates/courses/_shared_module_rail.html",
        "courses/templates/courses/shared_module.html",
    )

    def test_each_page_uses_the_deadline_tag_and_no_hand_written_stamp(self):
        for relative in self.TEMPLATES:
            with self.subTest(template=relative):
                source = (Path(settings.BASE_DIR) / relative).read_text(encoding="utf-8")
                self.assertTrue(
                    "{% deadline " in source or "courses/_homework_deadline.html" in source
                )
                self.assertNotIn("data-local-deadline", source)
                self.assertNotIn("user_deadline", source)
                self.assertNotIn("user_datetime", source)

    def test_the_saved_at_time_of_the_package_project_form_is_repainted_locally(self):
        """The community-base form prints "Last saved at" in UTC; the page's script
        marks that ``<time>`` as a local deadline so it reads in the viewer's zone."""

        script = (Path(settings.BASE_DIR) / "courses/static/time_left.js").read_text(
            encoding="utf-8"
        )

        self.assertIn("[data-project-status] time[datetime]", script)


class ProjectHeroDeadlineTests(ProjectViewTestBase):
    """The project hero names the deadline the learner can still act on."""

    def setUp(self):
        self.course = self.create_course()
        self.project = self.create_project()
        self.project.submission_due_date = SUBMISSION_DUE
        self.project.peer_review_due_date = PEER_REVIEW_DUE
        self.project.save()
        self.user = User.objects.create_user(**credentials, preferred_timezone="Europe/Berlin")
        self.enrollment = self.create_enrollment()

    def hero(self, response) -> str:
        body = response.content.decode()
        start = body.index('data-testid="project-meta"')
        return body[start : body.index("</p>", start)]

    def set_state(self, state: ProjectState) -> None:
        self.project.state = state.value
        self.project.save(update_fields=["state"])

    def submit(self) -> None:
        from courses.models import ProjectSubmission

        ProjectSubmission.objects.create(
            project=self.project,
            student=self.user,
            enrollment=self.enrollment,
            github_link="https://github.com/example/project",
            commit_id="1234567",
        )

    def results_url(self) -> str:
        return reverse(
            "cohort_project_results",
            args=[self.course.course.slug, self.course.identifier, self.project.slug],
        )

    def test_collecting_submissions_shows_the_submission_deadline_with_a_countdown(self):
        self.set_state(ProjectState.COLLECTING_SUBMISSIONS)

        hero = self.hero(self.authenticated_project_response())

        self.assertIn('<span class="submission-meta-due">Due <time', hero)
        self.assertIn(f">{SUBMISSION_DUE_BERLIN}<", hero)
        self.assertIn('class="time-left" data-deadline="2026-12-14T20:00:00+00:00"', hero)
        self.assertNotIn("Peer review due", hero)
        self.assertIn("account timezone</a>", hero)

    def test_peer_review_shows_the_peer_review_deadline_instead(self):
        self.set_state(ProjectState.PEER_REVIEWING)
        self.submit()

        response = self.authenticated_project_response()
        hero = self.hero(response)

        self.assertIn('<span class="submission-meta-due">Peer review due <time', hero)
        self.assertIn(f">{PEER_REVIEW_DUE_BERLIN}<", hero)
        self.assertIn('class="time-left" data-deadline="2026-12-21T20:00:00+00:00"', hero)
        self.assertNotIn(SUBMISSION_DUE_BERLIN, hero)
        self.assertIn("Submitted", hero)
        # The state notice names the same date as the thing to act on (issue #794).
        self.assertContains(response, "Finish your reviews by")
        self.assertEqual(response.content.decode().count(f">{PEER_REVIEW_DUE_BERLIN}<"), 2)

    def test_peer_review_deadline_is_shown_to_a_visitor_in_utc(self):
        self.set_state(ProjectState.PEER_REVIEWING)

        hero = self.hero(self.client.get(self.project_url()))

        self.assertIn("Peer review due", hero)
        self.assertIn(">Mon 21 Dec 2026, 20:00 GMT+00:00<", hero)
        self.assertIn(">in your timezone</span>", hero)

    def test_completed_project_goes_back_to_the_submission_deadline_without_a_countdown(self):
        self.set_state(ProjectState.COMPLETED)

        hero = self.hero(self.authenticated_project_response())

        self.assertIn(f">{SUBMISSION_DUE_BERLIN}<", hero)
        self.assertNotIn("Peer review due", hero)
        self.assertNotIn("time-left", hero)

    def test_the_state_notice_writes_its_date_in_the_schedule_form(self):
        self.set_state(ProjectState.PEER_REVIEWING)

        response = self.client.get(self.project_url())

        self.assertContains(response, "Reviews are due by")
        self.assertContains(response, ">Mon 21 Dec 2026, 20:00 GMT+00:00<", count=2)
        for marker in LONG_FORM_MARKERS:
            self.assertNotContains(response, marker)

    def test_project_grace_notice_uses_the_effective_close_for_both_viewers(self):
        self.set_state(ProjectState.COLLECTING_SUBMISSIONS)
        closing = SUBMISSION_DUE + timedelta(hours=12)
        with override_settings(
            COMMUNITY_BASE={
                **settings.COMMUNITY_BASE,
                "COURSEWORK_DEADLINE_START_AT": "2026-12-10T00:00:00Z",
            }
        ):
            with patch("django.utils.timezone.now", return_value=closing - timedelta(minutes=1)):
                anonymous = self.client.get(self.project_url())
                self.assertContains(
                    anonymous,
                    'the form still accepts submissions until <span class="deadline-stamp"><time',
                )
                self.assertContains(anonymous, ">Tue 15 Dec 2026, 08:00 GMT+00:00</time>")
                signed_in = self.authenticated_project_response()
                self.assertContains(
                    signed_in,
                    'the form still accepts submissions until <span class="deadline-stamp"><time',
                )
                self.assertContains(signed_in, ">Tue 15 Dec 2026, 09:00 GMT+01:00</time>")

            with patch("django.utils.timezone.now", return_value=closing):
                closed = self.authenticated_project_response()
                self.assertContains(
                    closed, 'Submissions closed on <span class="deadline-stamp"><time'
                )
                self.assertContains(closed, ">Tue 15 Dec 2026, 09:00 GMT+01:00</time>")
                self.assertNotContains(closed, "still accepts submissions")

    def test_project_that_has_not_opened_shows_its_scheduled_start(self):
        self.set_state(ProjectState.CLOSED)
        self.project.starts_at = SUBMISSION_DUE - timedelta(days=2)
        self.project.save(update_fields=["starts_at"])
        with patch(
            "django.utils.timezone.now",
            return_value=SUBMISSION_DUE - timedelta(days=3),
        ):
            response = self.client.get(self.project_url())
        self.assertContains(
            response, 'The submission form opens <span class="deadline-stamp"><time'
        )
        self.assertContains(response, ">Sat 12 Dec 2026, 20:00 GMT+00:00</time>")

    def test_project_scheduled_opening_takes_priority_over_announcement_start(self):
        self.set_state(ProjectState.CLOSED)
        self.project.starts_at = SUBMISSION_DUE - timedelta(days=2)
        self.project.opens_at = SUBMISSION_DUE - timedelta(days=1)
        self.project.save(update_fields=["starts_at", "opens_at"])
        with patch(
            "django.utils.timezone.now",
            return_value=SUBMISSION_DUE - timedelta(days=3),
        ):
            response = self.client.get(self.project_url())
        self.assertContains(
            response, 'The submission form opens <span class="deadline-stamp"><time'
        )
        self.assertContains(response, ">Sun 13 Dec 2026, 20:00 GMT+00:00</time>")
        self.assertNotContains(response, ">Sat 12 Dec 2026, 20:00 GMT+00:00</time>")

    def test_completed_project_links_a_submitter_to_their_results_first(self):
        self.set_state(ProjectState.COMPLETED)
        self.submit()

        body = self.authenticated_project_response().content.decode()

        link = f'href="{self.results_url()}">See your results</a>'
        self.assertIn(link, body)
        tag_start = body.rindex("<a ", 0, body.index(link))
        self.assertIn("cta-primary", body[tag_start : body.index(link)])
        self.assertLess(body.index(link), body.index(">Project statistics</a>"))

    def test_completed_project_offers_no_results_to_someone_who_did_not_submit(self):
        self.set_state(ProjectState.COMPLETED)

        signed_in = self.authenticated_project_response()
        self.client.logout()
        anonymous = self.client.get(self.project_url())

        for response in (signed_in, anonymous):
            self.assertNotContains(response, "See your results")
            self.assertContains(response, "Project statistics")

    def test_no_results_link_before_the_project_is_completed(self):
        self.set_state(ProjectState.PEER_REVIEWING)
        self.submit()

        response = self.authenticated_project_response()

        self.assertNotContains(response, "See your results")
        self.assertNotContains(response, self.results_url())


class ReviewListDeadlineTests(ProjectEvaluationTestBase):
    """The review list says when the reviews are due, not only each review form."""

    def setUp(self):
        self.course = self.create_course()
        self.project = self.create_project()
        self.project.submission_due_date = SUBMISSION_DUE
        self.project.peer_review_due_date = PEER_REVIEW_DUE
        self.project.save()
        self.user = User.objects.create_user(**eval_credentials, preferred_timezone="Europe/Berlin")
        self.enrollment = self.create_enrollment(self.user)
        self.submission = self.create_project_submission(
            self.user, self.enrollment, "https://github.com/example/mine"
        )
        self.url = reverse(
            "cohort_projects_eval",
            args=[self.course.course.slug, self.course.identifier, self.project.slug],
        )

    def deadline_line(self, response) -> str:
        body = response.content.decode()
        start = body.index('data-testid="review-deadline"')
        return body[start : body.index("</p>", start)]

    def test_the_review_list_shows_the_peer_review_deadline_and_countdown(self):
        self.client.login(**eval_credentials)

        response = self.client.get(self.url)
        line = self.deadline_line(response)

        self.assertIn('<span class="deadline-stamp">Peer review due <time', line)
        self.assertIn(f">{PEER_REVIEW_DUE_BERLIN}<", line)
        self.assertIn(
            'class="time-left time-left--inline" data-deadline="2026-12-21T20:00:00+00:00"', line
        )
        self.assertIn("account timezone</a>", line)
        # The countdown and the local repaint need the script on this page.
        self.assertContains(response, "time_left.js")
        # It leads the page: the learner reads it before the list of reviews.
        body = response.content.decode()
        self.assertLess(body.index('data-testid="review-deadline"'), body.index("Review progress"))

    def test_a_visitor_sees_the_deadline_too(self):
        line = self.deadline_line(self.client.get(self.url))

        self.assertIn(">Mon 21 Dec 2026, 20:00 GMT+00:00<", line)
        self.assertIn(">in your timezone</span>", line)

    def test_peer_review_uses_the_effective_close_during_grace_and_after(self):
        close = PEER_REVIEW_DUE + timedelta(hours=12)
        with override_settings(
            COMMUNITY_BASE={
                **settings.COMMUNITY_BASE,
                "COURSEWORK_DEADLINE_START_AT": "2026-12-10T00:00:00Z",
            }
        ):
            with patch("django.utils.timezone.now", return_value=close - timedelta(seconds=1)):
                line = self.deadline_line(self.client.get(self.url))
                self.assertIn("Late reviews are accepted until <time", line)
                self.assertIn(">Tue 22 Dec 2026, 08:00 GMT+00:00</time>", line)
            with patch("django.utils.timezone.now", return_value=close):
                line = self.deadline_line(self.client.get(self.url))
                self.assertIn("Peer review closed <time", line)
                self.assertIn(">Tue 22 Dec 2026, 08:00 GMT+00:00</time>", line)

    def test_a_project_outside_peer_review_shows_no_review_deadline(self):
        for state in (ProjectState.COLLECTING_SUBMISSIONS, ProjectState.COMPLETED):
            with self.subTest(state=state):
                self.project.state = state.value
                self.project.save(update_fields=["state"])
                self.client.login(**eval_credentials)

                response = self.client.get(self.url)

                self.assertNotContains(response, 'data-testid="review-deadline"')
                self.assertNotContains(response, "Peer review due")


class ProjectStatisticsUpdatedTimeTests(ProjectViewTestBase):
    """ "Updated" on the statistics page is a local time, and the script that
    repaints it is on the page (it used a class no loaded script handled)."""

    def setUp(self):
        self.course = self.create_course()
        self.project = self.create_project()
        self.project.state = ProjectState.COMPLETED.value
        self.project.save()
        self.user = User.objects.create_user(**credentials, preferred_timezone="Europe/Berlin")

    def test_updated_time_is_the_schedule_form_in_the_viewers_timezone(self):
        from accounts.services.timezones import format_user_datetime
        from courses.models import ProjectStatistics

        self.client.login(**credentials)
        url = reverse(
            "cohort_project_statistics",
            args=[self.course.course.slug, self.course.identifier, self.project.slug],
        )

        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        stats = ProjectStatistics.objects.get(project=self.project)
        expected = format_user_datetime(
            stats.last_calculated, self.user, fmt=SCHEDULE_DATETIME_FORMAT
        )
        self.assertContains(
            response,
            'data-local-deadline="schedule" title="GMT+01:00 Europe/Berlin">'
            f"{expected} GMT+01:00</time>",
        )
        self.assertContains(response, "time_left.js")
        self.assertNotContains(response, "local-date")
