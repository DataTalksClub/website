"""A project says what comes next and when, in every phase, on every surface (issue #794).

Learners asked in Slack where, when and how peer review happens after they
submit: the project page showed one date and "submissions closed", the
peer-reviews page an undated "this form will open", the cohort row one date,
and the confirmation email nothing.  These tests pin the one timeline all four
surfaces now read (``courses.services.project_timeline``): its boundaries
against the write gates, and the copy of each phase for each reader.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from community_base.mail.backends.ses_local import render_delivery
from community_base.mail.models import EmailDelivery
from django.conf import settings
from django.test import TestCase

from accounts.models import User
from core.page_cache import PAGE_TRANSITION_AT_ATTR
from courses.course_page_content import cohort_project_schedule_rows
from courses.models.cohort import Cohort, Course, DeliveryMode, Enrollment
from courses.models.project import (
    PeerReview,
    PeerReviewState,
    Project,
    ProjectState,
    ProjectSubmission,
)
from courses.services.deadline_availability import (
    project_accepting_reviews,
    project_accepting_submissions,
)
from courses.services.project_timeline import ProjectPhase, project_timeline
from courses.views.project_confirmation_context import (
    ProjectConfirmationData,
    project_confirmation_context,
    project_confirmation_timeline_context,
)

NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)
ACTIVATED = datetime(2026, 12, 10, tzinfo=UTC)
GRACE = timedelta(hours=12)
SECOND = timedelta(seconds=1)
# X, C, Y, R of the managed project every phase test moves the clock across.
X = datetime(2026, 12, 21, 23, tzinfo=UTC)
C = X + GRACE
Y = datetime(2026, 12, 28, 23, tzinfo=UTC)
R = Y + GRACE

X_TEXT = "Mon 21 Dec 2026, 23:00 GMT+00:00"
C_TEXT = "Tue 22 Dec 2026, 11:00 GMT+00:00"
Y_TEXT = "Mon 28 Dec 2026, 23:00 GMT+00:00"
R_TEXT = "Tue 29 Dec 2026, 11:00 GMT+00:00"


class TimelineTestBase(TestCase):
    """A live cohort with one managed project, and a clock the test moves."""

    deadline_start_at = ACTIVATED.isoformat()

    def setUp(self) -> None:
        config = {
            **settings.COMMUNITY_BASE,
            "COURSEWORK_DEADLINE_START_AT": self.deadline_start_at,
        }
        self.enterContext(self.settings(COMMUNITY_BASE=config))
        self.clock = self.enterContext(patch("django.utils.timezone.now", return_value=NOW))
        self.family = Course.objects.create(slug="timeline-course", title="Timeline course")
        self.cohort = Cohort.objects.create(
            course=self.family,
            slug="timeline-course-2026",
            title="Timeline course 2026",
            year=2026,
            identifier="2026",
        )
        self.project = self.make_project(self.cohort)
        self.base_path = "/courses/timeline-course/2026/project/capstone"
        self.learner = User.objects.create_user(
            username="learner", email="learner@example.test", password="pw"
        )

    def make_project(self, cohort: Cohort, **kwargs) -> Project:
        values = {
            "course": cohort,
            "slug": "capstone",
            "title": "Capstone",
            "submission_due_date": X,
            "peer_review_due_date": Y,
            "state": ProjectState.COLLECTING_SUBMISSIONS.value,
        }
        values.update(kwargs)
        return Project.objects.create(**values)

    def at(self, moment: datetime) -> None:
        self.clock.return_value = moment

    def set_state(self, state: ProjectState) -> None:
        self.project.state = state.value
        self.project.save(update_fields=["state"])

    def submit(self, user: User | None = None, *, project: Project | None = None):
        user = user or self.learner
        project = project or self.project
        enrollment, _ = Enrollment.objects.get_or_create(student=user, course=project.course)
        return ProjectSubmission.objects.create(
            project=project,
            student=user,
            enrollment=enrollment,
            github_link="https://github.com/example/capstone",
            commit_id="1234567",
        )

    def assign_reviews(self, reviewer: ProjectSubmission, *, done: int, total: int = 3) -> None:
        for index in range(total):
            author = User.objects.create_user(
                username=f"peer-{reviewer.pk}-{index}",
                email=f"peer-{reviewer.pk}-{index}@example.test",
                password="pw",
            )
            PeerReview.objects.create(
                submission_under_evaluation=self.submit(author),
                reviewer=reviewer,
                note_to_peer="",
                state=(
                    PeerReviewState.SUBMITTED.value
                    if index < done
                    else PeerReviewState.TO_REVIEW.value
                ),
            )

    def page(self, path: str = "", *, user: User | None = None) -> str:
        if user is not None:
            self.client.force_login(user)
        response = self.client.get(self.base_path + path)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def notice(self, path: str = "", *, user: User | None = None) -> str:
        """The state notice as plain text, tags and extra whitespace removed."""

        html = self.page(path, user=user)
        self.assertEqual(html.count('data-testid="project-phase-notice"'), 1)
        start = html.index('data-testid="project-phase-notice"')
        fragment = html[start : html.index("</div>", start)]
        fragment = fragment[fragment.index(">") + 1 :]
        return _plain_text(fragment)


def _plain_text(fragment: str) -> str:
    import re

    # The deadline tag adds a screen-reader timezone note inside each <time>.
    fragment = re.sub(r'<span class="sr-only">.*?</span>', "", fragment, flags=re.DOTALL)
    text = re.sub(r"<[^>]+>", "", fragment)
    # Whitespace is collapsed and nothing else: a date followed by a space and
    # then a full stop would show here, as it would on the page.
    return re.sub(r"\s+", " ", text).strip()


class TimelineServiceTests(TimelineTestBase):
    def phase_at(self, moment: datetime, project: Project | None = None) -> ProjectPhase:
        return project_timeline(project or self.project, now=moment).phase

    def test_managed_live_project_changes_phase_exactly_at_each_instant(self) -> None:
        self.assertEqual(self.phase_at(X - SECOND), ProjectPhase.OPEN)
        self.assertEqual(self.phase_at(X), ProjectPhase.LATE)
        self.assertEqual(self.phase_at(C - SECOND), ProjectPhase.LATE)
        self.assertEqual(self.phase_at(C), ProjectPhase.AWAITING_ASSIGNMENT)

        self.set_state(ProjectState.PEER_REVIEWING)
        self.assertEqual(self.phase_at(Y - SECOND), ProjectPhase.REVIEWING)
        self.assertEqual(self.phase_at(Y), ProjectPhase.REVIEWING)
        self.assertEqual(self.phase_at(R - SECOND), ProjectPhase.REVIEWING)
        self.assertEqual(self.phase_at(R), ProjectPhase.AWAITING_RESULTS)

        self.set_state(ProjectState.COMPLETED)
        self.assertEqual(self.phase_at(R), ProjectPhase.COMPLETED)
        self.set_state(ProjectState.CLOSED)
        self.assertEqual(self.phase_at(X - SECOND), ProjectPhase.NOT_OPEN)
        self.assertEqual(self.phase_at(C), ProjectPhase.NOT_OPEN)

    def test_phase_agrees_with_the_write_gates_at_every_boundary(self) -> None:
        submitting = {ProjectPhase.OPEN, ProjectPhase.LATE}
        for moment in (X - SECOND, X, C - SECOND, C):
            self.at(moment)
            with self.subTest(gate="submissions", moment=moment):
                self.assertEqual(
                    self.phase_at(moment) in submitting,
                    project_accepting_submissions(self.project),
                )
        self.set_state(ProjectState.PEER_REVIEWING)
        for moment in (Y - SECOND, Y, R - SECOND, R):
            self.at(moment)
            with self.subTest(gate="reviews", moment=moment):
                self.assertEqual(
                    self.phase_at(moment) == ProjectPhase.REVIEWING,
                    project_accepting_reviews(self.project),
                )

    def test_managed_live_project_has_all_four_instants_and_publishes_the_review_date(
        self,
    ) -> None:
        timeline = project_timeline(self.project, now=NOW)

        self.assertEqual(
            (
                timeline.submission_due,
                timeline.submissions_close,
                timeline.review_due,
                timeline.reviews_close,
            ),
            (X, C, Y, R),
        )
        self.assertTrue(timeline.automated)
        self.assertTrue(timeline.review_due_published)
        self.assertEqual(timeline.review_start, C)
        self.assertEqual(timeline.scoring_start, R)
        self.assertEqual(timeline.reviews_required, 3)

    def test_unmanaged_live_project_never_closes_on_a_date_and_publishes_no_review_date(
        self,
    ) -> None:
        before_rollout = ACTIVATED - timedelta(days=30)
        project = self.make_project(
            self.cohort,
            slug="old",
            submission_due_date=before_rollout,
            peer_review_due_date=before_rollout + timedelta(days=7),
        )

        self.assertEqual(self.phase_at(before_rollout - SECOND, project), ProjectPhase.OPEN)
        self.assertEqual(self.phase_at(before_rollout, project), ProjectPhase.LATE)
        self.assertEqual(self.phase_at(NOW, project), ProjectPhase.LATE)
        self.assertTrue(project_accepting_submissions(project))
        timeline = project_timeline(project, now=NOW)
        self.assertIsNone(timeline.submissions_close)
        self.assertIsNone(timeline.reviews_close)
        self.assertFalse(timeline.automated)
        self.assertFalse(timeline.review_due_published)
        self.assertIsNone(timeline.review_start)

        project.state = ProjectState.PEER_REVIEWING.value
        self.assertEqual(self.phase_at(NOW, project), ProjectPhase.REVIEWING)
        in_review = project_timeline(project, now=NOW)
        # Once reviews are assigned the stored date is the real one.
        self.assertTrue(in_review.review_due_published)
        self.assertIsNone(in_review.scoring_start)

    def test_self_paced_project_stays_open_past_every_date(self) -> None:
        practice = Cohort.objects.create(
            course=self.family,
            slug="timeline-course-self-paced",
            title="Self-paced",
            year=2025,
            identifier="self-paced",
            delivery_mode=DeliveryMode.SELF_PACED,
        )
        project = self.make_project(practice)

        for moment in (X, C, R + timedelta(days=30)):
            self.at(moment)
            with self.subTest(moment=moment):
                self.assertEqual(self.phase_at(moment, project), ProjectPhase.LATE)
                self.assertTrue(project_accepting_submissions(project))
        timeline = project_timeline(project, now=C)
        self.assertIsNone(timeline.submissions_close)
        self.assertFalse(timeline.automated)
        self.assertFalse(timeline.review_due_published)

    def test_automation_switched_off_keeps_the_form_close_but_promises_no_start(self) -> None:
        timeline = project_timeline(self.project, now=NOW, automation=False)

        # The form still stops saving at C: that gate does not read the switch.
        self.assertEqual(timeline.submissions_close, C)
        self.assertFalse(timeline.automated)
        self.assertFalse(timeline.review_due_published)
        self.assertIsNone(timeline.review_start)
        self.assertIsNone(timeline.scoring_start)

    def test_review_date_not_after_the_close_is_not_published_before_assignment(self) -> None:
        self.project.peer_review_due_date = C - timedelta(hours=1)

        timeline = project_timeline(self.project, now=NOW)

        self.assertTrue(timeline.automated)
        self.assertFalse(timeline.review_due_published)
        self.assertIsNone(timeline.published_review_due)
        # Peer review still starts after C; only the "by" date is left out.
        self.assertEqual(timeline.review_start, C)


class ProjectPageNoticeTests(TimelineTestBase):
    def test_open_signed_out_shows_both_dates_the_count_and_one_login_action(self) -> None:
        html = self.page()
        notice = self.notice()

        self.assertEqual(
            notice,
            "Log in to submit this project "
            f"Submit by {X_TEXT}. Peer review starts after {C_TEXT}. "
            f"You then review 3 projects on the peer-reviews page by {Y_TEXT}. "
            "Log in to submit",
        )
        self.assertIn(f'href="{self.base_path}/eval"', html)
        self.assertEqual(html.count("Log in to submit</"), 1)
        self.assertNotIn("Submitted", notice)

    def test_open_signed_in_without_a_submission(self) -> None:
        self.assertEqual(
            self.notice(user=self.learner),
            "Submissions are open "
            f"Submit by {X_TEXT}. Peer review starts after {C_TEXT}. "
            f"You then review 3 projects on the peer-reviews page by {Y_TEXT}.",
        )

    def test_open_submitter_reads_saved_until_when_and_what_follows(self) -> None:
        self.submit()

        self.assertEqual(
            self.notice(user=self.learner),
            "Your submission is saved "
            f"You can change your submission until the deadline, {X_TEXT}. "
            f"Peer review starts after {C_TEXT}. "
            "Your 3 projects to review then appear on the peer-reviews page "
            f"and arrive by email. Review them by {Y_TEXT}.",
        )

    def test_email_is_not_promised_to_a_learner_who_turned_submission_mail_off(self) -> None:
        self.learner.email_submission_confirmations = False
        self.learner.save(update_fields=["email_submission_confirmations"])
        self.submit()

        notice = self.notice(user=self.learner)

        self.assertIn("appear on the peer-reviews page.", notice)
        self.assertNotIn("email", notice)

    def test_one_project_to_review_is_singular(self) -> None:
        self.project.number_of_peers_to_evaluate = 1
        self.project.save(update_fields=["number_of_peers_to_evaluate"])

        self.assertIn("You then review 1 project on the peer-reviews page", self.notice())

    def test_late_names_the_close_as_the_last_moment_and_not_the_passed_deadline(self) -> None:
        self.at(X + timedelta(hours=1))

        signed_out = self.notice()
        self.submit()
        submitter = self.notice(user=self.learner)

        self.assertEqual(
            signed_out,
            "Log in to submit this project "
            f"The deadline has passed, but the form still accepts submissions until {C_TEXT}. "
            f"Peer review starts after {C_TEXT}. "
            f"You then review 3 projects on the peer-reviews page by {Y_TEXT}. "
            "Log in to submit",
        )
        self.assertEqual(
            submitter,
            "Your submission is saved "
            f"Changes are accepted until {C_TEXT}. Peer review starts after {C_TEXT}. "
            "Your 3 projects to review then appear on the peer-reviews page "
            f"and arrive by email. Review them by {Y_TEXT}.",
        )
        self.assertNotIn("Submit by", signed_out + submitter)

    def test_late_signed_in_without_a_submission_is_told_they_can_still_submit(self) -> None:
        self.at(X + timedelta(hours=1))

        notice = self.notice(user=self.learner)

        self.assertTrue(
            notice.startswith(
                "You can still submit "
                f"The deadline has passed, but the form still accepts submissions until {C_TEXT}."
            ),
            notice,
        )

    def test_a_scheduled_opening_is_dated_and_a_passed_one_is_not(self) -> None:
        self.project.state = ProjectState.CLOSED.value
        self.project.opens_at = X - timedelta(days=3)
        self.project.save(update_fields=["state", "opens_at"])

        self.at(X - timedelta(days=4))
        ahead = self.notice()
        self.at(X - timedelta(days=2))
        behind = self.notice()

        self.assertIn("The submission form opens Fri 18 Dec 2026, 23:00 GMT+00:00.", ahead)
        self.assertIn(f"Submit by {X_TEXT}.", ahead)
        self.assertNotIn("18 Dec", behind)
        self.assertIn(f"opens here before the deadline, {X_TEXT}.", behind)

    def test_after_the_review_deadline_the_notice_names_the_last_moment(self) -> None:
        self.submit()
        self.project.state = ProjectState.PEER_REVIEWING.value
        self.project.save(update_fields=["state"])
        self.at(Y + timedelta(hours=1))

        submitter = self.notice(user=self.learner)
        self.client.logout()
        signed_out = self.notice()

        for text in (submitter, signed_out):
            self.assertIn(f"Late reviews are accepted until {R_TEXT}", text)
            self.assertNotIn(Y_TEXT, text)

    def test_the_form_stops_offering_changes_when_submissions_close(self) -> None:
        # The save is refused from the close on; the form must not offer it.
        self.submit()
        self.at(C - timedelta(minutes=1))
        while_late = self.page(user=self.learner)
        self.at(C + timedelta(minutes=1))
        after_close = self.page(user=self.learner)

        self.assertIn("Update submission", while_late)
        self.assertNotIn("Update submission", after_close)
        self.assertNotIn("before the deadline", after_close)
        self.assertIn("Your submission can no longer be changed", after_close)

    def test_awaiting_assignment_tells_nobody_that_reviews_are_assigned(self) -> None:
        self.at(C + timedelta(minutes=1))
        outsider = User.objects.create_user(
            username="outsider", email="outsider@example.test", password="pw"
        )
        self.submit()

        signed_out = self.notice()
        no_submission = self.notice(user=outsider)
        submitter = self.notice(user=self.learner)

        self.assertEqual(
            signed_out,
            f"Submissions closed on {C_TEXT} Peer review has not started yet. "
            "Log in to see the status of your submission.",
        )
        self.assertEqual(
            no_submission,
            f"Submissions closed on {C_TEXT} You did not submit this project. "
            "Peer review has not started yet. Once it starts, you can volunteer to "
            "review projects on the peer-reviews page.",
        )
        self.assertEqual(
            submitter,
            f"Submissions closed on {C_TEXT} Your submission can no longer be changed. "
            "Reviews are not assigned yet. When they are, your 3 projects to review "
            f"appear on the peer-reviews page and arrive by email. Review them by {Y_TEXT}.",
        )
        for text in (signed_out, no_submission, submitter):
            self.assertNotIn("Log in to submit", text)
            self.assertNotIn("starts after", text)

    def test_reviewing_submitter_sees_progress_the_deadline_and_the_review_action(self) -> None:
        self.set_state(ProjectState.PEER_REVIEWING)
        self.at(C + timedelta(hours=1))
        submission = self.submit()
        self.assign_reviews(submission, done=1)
        # A volunteered review is not one of the required three.
        volunteer_target = self.submit(
            User.objects.create_user(username="extra", email="extra@example.test", password="pw")
        )
        PeerReview.objects.create(
            submission_under_evaluation=volunteer_target,
            reviewer=submission,
            note_to_peer="",
            optional=True,
            state=PeerReviewState.SUBMITTED.value,
        )

        html = self.page(user=self.learner)
        notice = self.notice(user=self.learner)
        reviews_page = self.page("/eval", user=self.learner)

        self.assertEqual(
            notice,
            "Peer review is open 1 of 3 reviews done. "
            f"Finish your reviews by {Y_TEXT}: you pass the project only when all of them "
            "are submitted. Your submission can no longer be changed. Review your peers",
        )
        self.assertIn(f'href="{self.base_path}/eval"', html)
        self.assertIn("callout-attention", html)
        # The same count the peer-reviews page shows.
        self.assertIn("<strong>1 / 3</strong>", reviews_page)

    def test_reviewing_submitter_with_every_review_done_reads_complete(self) -> None:
        self.set_state(ProjectState.PEER_REVIEWING)
        self.at(C + timedelta(hours=1))
        self.assign_reviews(self.submit(), done=3)

        notice = self.notice(user=self.learner)

        self.assertEqual(
            notice,
            "Your reviews are complete 3 of 3 reviews done. "
            "Your submission can no longer be changed. "
            f"Scoring runs after {R_TEXT}. Your results then appear on the results page "
            "and arrive by email. See your peer reviews.",
        )
        self.assertNotIn("Review your peers", notice)

    def test_reviewing_without_a_submission_and_signed_out(self) -> None:
        self.set_state(ProjectState.PEER_REVIEWING)
        self.at(C + timedelta(hours=1))

        signed_out = self.notice()
        no_submission = self.notice(user=self.learner)

        self.assertEqual(
            signed_out,
            "Peer review is in progress Log in to see your submission and the projects "
            f"you need to evaluate. Reviews are due by {Y_TEXT}.",
        )
        self.assertEqual(
            no_submission,
            "Peer review is open You did not submit this project, and submissions are "
            "closed. You can still volunteer to review projects on the peer-reviews page. "
            f"Reviews are due by {Y_TEXT}.",
        )
        self.assertNotIn("reviews done", signed_out + no_submission)

    def test_awaiting_results_says_where_results_appear_and_when_scoring_runs(self) -> None:
        self.set_state(ProjectState.PEER_REVIEWING)
        self.at(R + timedelta(minutes=1))
        self.assign_reviews(self.submit(), done=2)

        signed_out = self.notice()
        submitter = self.notice(user=self.learner)

        self.assertEqual(
            signed_out,
            f"Peer review is closed Scoring runs after {R_TEXT}. "
            "Results are then published on the results page. "
            "Log in to see the status of your submission.",
        )
        self.assertEqual(
            submitter,
            f"Peer review is closed 2 of 3 reviews done. Scoring runs after {R_TEXT}. "
            "Your results then appear on the results page and arrive by email.",
        )

    def test_completed_links_the_results_page_for_a_submitter(self) -> None:
        self.set_state(ProjectState.COMPLETED)
        self.at(R + timedelta(days=1))
        self.submit()

        html = self.page(user=self.learner)
        notice = self.notice(user=self.learner)

        self.assertEqual(
            notice,
            "Results are published Your submission is shown below and can no longer be "
            "changed. Your score is on the results page.",
        )
        self.assertIn(f'href="{self.base_path}/results"', html)
        self.assertIn("See your results", html)

    def test_not_open_keeps_its_copy_and_adds_the_dates(self) -> None:
        self.set_state(ProjectState.CLOSED)

        self.assertEqual(
            self.notice(),
            "Submissions are not open yet "
            f"The submission form opens here before the deadline, {X_TEXT}. "
            f"Peer reviews are due by {Y_TEXT}.",
        )

    def test_hero_shows_one_date_and_at_most_one_countdown_in_every_phase(self) -> None:
        cases = (
            (ProjectState.CLOSED, NOW, "Due"),
            (ProjectState.COLLECTING_SUBMISSIONS, NOW, "Due"),
            (ProjectState.COLLECTING_SUBMISSIONS, X + SECOND, "Due"),
            (ProjectState.COLLECTING_SUBMISSIONS, C + SECOND, "Due"),
            (ProjectState.PEER_REVIEWING, C + timedelta(hours=1), "Peer review due"),
            (ProjectState.PEER_REVIEWING, Y + SECOND, "Late reviews are accepted until"),
            (ProjectState.PEER_REVIEWING, R + SECOND, "Peer review closed"),
            (ProjectState.COMPLETED, R + timedelta(days=1), "Due"),
        )
        for state, moment, label in cases:
            self.set_state(state)
            self.at(moment)
            with self.subTest(state=state, moment=moment):
                html = self.page()
                start = html.index('data-testid="project-meta"')
                hero = html[start : html.index("</p>", start)]
                self.assertEqual(hero.count("<time "), 1)
                self.assertLessEqual(hero.count("data-deadline="), 1)
                self.assertIn(f"{label} <time", hero)
                self.assertEqual(html.count('data-testid="project-phase-notice"'), 1)

    def test_signed_out_reader_keeps_the_login_action_behind_the_approval_wall(self) -> None:
        # The wall blocks every signed-out visitor, approved or not.
        self.cohort.requires_registration_approval = True
        self.cohort.save(update_fields=["requires_registration_approval"])
        for moment, date in ((NOW, X_TEXT), (X + timedelta(hours=1), C_TEXT)):
            self.at(moment)
            with self.subTest(moment=moment):
                notice = self.notice()
                self.assertTrue(notice.startswith("Log in to submit this project"), notice)
                self.assertIn(date, notice)
                self.assertIn(Y_TEXT, notice)

        self.assertNotIn('data-testid="project-phase-notice"', self.page(user=self.learner))

    def test_a_project_closed_by_hand_never_says_it_did_not_open(self) -> None:
        self.submit()
        self.set_state(ProjectState.CLOSED)
        self.at(C + timedelta(hours=1))
        for brief in ("", "Build something."):
            self.project.description = brief
            self.project.save(update_fields=["description"])
            self.client.logout()
            with self.subTest(brief=brief):
                signed_out = self.notice()
                submitter = self.notice(user=self.learner)
                reviews = self.notice("/eval", user=self.learner)
                for text in (signed_out, submitter, reviews):
                    self.assertIn(f"The deadline was {X_TEXT}.", text)
                    self.assertNotIn("did not open", text)
                self.assertIn("Submissions are closed", submitter)
                self.assertIn(
                    "Your submission is shown below and can no longer be changed.", submitter
                )
                self.assertIn("Your submission can no longer be changed.", reviews)
                self.assertIn("Log in to see the status of your submission.", signed_out)

    def test_a_signed_out_copy_expires_at_the_next_instant(self) -> None:
        for moment, expires in ((NOW, X), (X + SECOND, C), (C + SECOND, Y)):
            self.at(moment)
            with self.subTest(moment=moment):
                response = self.client.get(self.base_path)
                self.assertEqual(
                    getattr(response.wsgi_request, PAGE_TRANSITION_AT_ATTR), expires.timestamp()
                )

    def test_a_page_view_writes_nothing(self) -> None:
        self.page(user=self.learner)

        self.assertFalse(ProjectSubmission.objects.exists())
        self.assertFalse(Enrollment.objects.exists())
        self.project.refresh_from_db()
        self.assertEqual(self.project.state, ProjectState.COLLECTING_SUBMISSIONS.value)


class NonAutomatedProjectTests(TimelineTestBase):
    """No surface promises a date the system does not keep."""

    def assert_no_automatic_instant(self, text: str) -> None:
        self.assertNotIn("starts after Tue", text)
        self.assertNotIn("starts after Mon", text)
        self.assertNotIn(C_TEXT, text)
        self.assertNotIn(Y_TEXT, text)
        self.assertNotIn(R_TEXT, text)

    def test_unmanaged_deadline_says_the_sequence_and_the_place_only(self) -> None:
        self.enterContext(
            self.settings(
                COMMUNITY_BASE={**settings.COMMUNITY_BASE, "COURSEWORK_DEADLINE_START_AT": ""}
            )
        )
        self.submit()

        signed_out = self.notice()
        submitter = self.notice(user=self.learner)
        reviews_page = self.notice("/eval", user=self.learner)

        self.assertEqual(
            signed_out,
            f"Log in to submit this project Submit by {X_TEXT}. "
            "Peer review starts after course staff close submissions. "
            "You then review 3 projects on the peer-reviews page. Log in to submit",
        )
        for text in (signed_out, submitter, reviews_page):
            self.assert_no_automatic_instant(text)

    def test_unmanaged_deadline_keeps_the_form_open_past_the_deadline(self) -> None:
        self.enterContext(
            self.settings(
                COMMUNITY_BASE={**settings.COMMUNITY_BASE, "COURSEWORK_DEADLINE_START_AT": ""}
            )
        )
        self.at(C + timedelta(days=1))

        notice = self.notice()

        self.assertEqual(
            notice,
            "Log in to submit this project "
            "The deadline has passed, but the form still accepts submissions. "
            "Peer review starts after course staff close submissions. "
            "You then review 3 projects on the peer-reviews page. Log in to submit",
        )

    def test_automation_switched_off_promises_no_start_and_no_review_date(self) -> None:
        self.enterContext(
            patch("courses.services.project_timeline.automation_enabled", return_value=False)
        )
        self.submit()

        for text in (
            self.notice(),
            self.notice("/eval"),
            self.notice(user=self.learner),
        ):
            with self.subTest(text=text):
                self.assert_no_automatic_instant(text)
                self.assertIn("after course staff close submissions", text)

    def test_review_date_not_after_the_close_drops_only_the_by_date(self) -> None:
        self.project.peer_review_due_date = C - timedelta(hours=1)
        self.project.save(update_fields=["peer_review_due_date"])

        notice = self.notice()

        self.assertEqual(
            notice,
            f"Log in to submit this project Submit by {X_TEXT}. "
            f"Peer review starts after {C_TEXT}. "
            "You then review 3 projects on the peer-reviews page. Log in to submit",
        )

    def test_self_paced_reader_sees_only_the_practice_notice(self) -> None:
        practice = Cohort.objects.create(
            course=self.family,
            slug="timeline-course-self-paced",
            title="Self-paced",
            year=2025,
            identifier="self-paced",
            delivery_mode=DeliveryMode.SELF_PACED,
        )
        self.make_project(practice)

        path = "/courses/timeline-course/self-paced/project/capstone"
        signed_out = self.client.get(path).content.decode()
        self.client.force_login(self.learner)
        response = self.client.get(path)

        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("practice-mode", html)
        self.assertNotIn('data-testid="project-phase-notice"', html)
        # A self-paced edition takes no graded work: no peer review is promised,
        # to the practising learner or to a visitor.
        for text in (html, signed_out):
            self.assertNotIn("Peer review starts after", text)
            self.assertNotIn("You then review", text)


class PeerReviewsPageBeforeAssignmentTests(TimelineTestBase):
    UNDATED = "This form will open after the Project deadline has passed"

    def test_open_gives_each_reader_the_dated_copy(self) -> None:
        signed_out = self.notice("/eval")
        no_submission = self.notice("/eval", user=self.learner)
        self.submit()
        submitter = self.notice("/eval", user=self.learner)

        self.assertEqual(
            signed_out,
            f"Peer review has not started Submit by {X_TEXT}. "
            f"Peer review starts after {C_TEXT}. "
            f"You then review 3 projects on this page by {Y_TEXT}. "
            "Log in to see the projects you need to evaluate once peer review starts.",
        )
        self.assertEqual(
            no_submission,
            f"Peer review has not started Submit by {X_TEXT}. "
            f"Peer review starts after {C_TEXT}. "
            f"You then review 3 projects on this page by {Y_TEXT}.",
        )
        self.assertEqual(
            submitter,
            "Peer review has not started "
            f"You can change your submission until the deadline, {X_TEXT}. "
            f"Peer review starts after {C_TEXT}. "
            "Your 3 projects to review then appear on this page and arrive by email. "
            f"Review them by {Y_TEXT}.",
        )
        self.assertNotIn(self.UNDATED, self.page("/eval"))

    def test_the_page_offers_no_submit_or_review_button_before_assignment(self) -> None:
        html = self.page("/eval")

        self.assertNotIn("Log in to submit", html)
        self.assertNotIn("Review your peers", html)

    def test_late_and_awaiting_assignment_are_dated_too(self) -> None:
        self.submit()
        self.at(X + timedelta(hours=1))
        late = self.notice("/eval", user=self.learner)
        self.at(C + timedelta(minutes=1))
        awaiting = self.notice("/eval", user=self.learner)

        self.assertEqual(
            late,
            f"Peer review has not started Changes are accepted until {C_TEXT}. "
            f"Peer review starts after {C_TEXT}. "
            "Your 3 projects to review then appear on this page and arrive by email. "
            f"Review them by {Y_TEXT}.",
        )
        self.assertEqual(
            awaiting,
            f"Submissions closed on {C_TEXT} Your submission can no longer be changed. "
            "Reviews are not assigned yet. When they are, your 3 projects to review "
            f"appear on this page and arrive by email. Review them by {Y_TEXT}.",
        )

    def test_not_open_project_points_at_the_project_page(self) -> None:
        self.set_state(ProjectState.CLOSED)

        self.assertEqual(
            self.notice("/eval", user=self.learner),
            "Peer review has not started "
            f"The submission form opens on the project page before the deadline, {X_TEXT}. "
            f"Peer reviews are due by {Y_TEXT}.",
        )

    def test_the_notice_sentences_are_inline_so_they_flow(self) -> None:
        html = self.page("/eval")
        start = html.index('data-testid="project-phase-notice"')
        notice = html[start : html.index("</div>", start)]

        # One paragraph of sentences plus the login line: no element that
        # would put a date, a link or a full stop on a line of its own.
        self.assertEqual(notice.count("<p>"), 2)
        for block in ("<div", "<li", "<br", "<ul"):
            self.assertNotIn(block, notice)

    def test_after_reviews_close_the_page_says_results_follow_scoring(self) -> None:
        self.set_state(ProjectState.PEER_REVIEWING)
        self.at(R + timedelta(minutes=1))
        self.assign_reviews(self.submit(), done=2)

        text = _plain_text(self.page("/eval", user=self.learner))

        self.assertIn(
            f"Peer review form is closed. Scoring runs after {R_TEXT}. "
            "Your results then appear on the results page and arrive by email.",
            text,
        )

    def test_reviewing_page_keeps_its_own_progress_and_draws_no_phase_notice(self) -> None:
        self.set_state(ProjectState.PEER_REVIEWING)
        self.at(C + timedelta(hours=1))
        self.assign_reviews(self.submit(), done=1)

        html = self.page("/eval", user=self.learner)

        self.assertNotIn('data-testid="project-phase-notice"', html)
        self.assertIn("Review progress", html)
        self.assertIn("<strong>1 / 3</strong>", html)


class CohortProjectRowTests(TimelineTestBase):
    def row(self, *, submitted: bool = False, is_authenticated: bool = False):
        vars(self.project)["submitted"] = submitted
        return cohort_project_schedule_rows(
            self.cohort,
            [self.project],
            is_authenticated=is_authenticated,
        )[0]

    def test_open_row_counts_down_to_the_submission_date(self) -> None:
        row = self.row()

        self.assertEqual(row.when.text, "Mon 21 Dec 2026")
        self.assertEqual(row.when.deadline_iso, X.isoformat())
        self.assertTrue(row.when.date_only)
        self.assertEqual(row.url, self.base_path)
        self.assertFalse(row.done)
        self.assertEqual(row.status_label, "")

    def test_reviewing_row_shows_the_review_date_only_for_a_submitter(self) -> None:
        self.set_state(ProjectState.PEER_REVIEWING)
        self.at(C + timedelta(hours=1))

        submitter = self.row(submitted=True, is_authenticated=True)
        visitor = self.row()

        self.assertEqual(submitter.when.text, "Mon 28 Dec 2026")
        self.assertEqual(submitter.when.deadline_iso, Y.isoformat())
        self.assertFalse(submitter.when.past)
        self.assertEqual(submitter.url, f"{self.base_path}/eval")
        self.assertEqual(visitor.when.text, "Mon 21 Dec 2026")
        self.assertEqual(visitor.when.deadline_iso, X.isoformat())
        self.assertTrue(visitor.when.past)
        self.assertTrue(visitor.done)

    def test_completed_row_keeps_the_completed_note_and_reads_past(self) -> None:
        self.set_state(ProjectState.COMPLETED)
        self.at(R + timedelta(days=1))

        row = self.row(is_authenticated=True)

        self.assertEqual(row.when.note, "Completed")
        self.assertEqual(row.when.text, "Mon 28 Dec 2026")
        self.assertEqual(row.when.deadline_iso, "")
        self.assertEqual(row.url, f"{self.base_path}/results")
        self.assertTrue(row.done)

    def test_completed_row_without_a_review_deadline_omits_the_deadline_block(self) -> None:
        self.set_state(ProjectState.COMPLETED)
        vars(self.project)["peer_review_due_date"] = None

        row = self.row(is_authenticated=True)

        self.assertIsNone(row.when)
        self.assertEqual(row.url, f"{self.base_path}/results")

    def test_unpublished_review_date_leaves_the_named_submission_date(self) -> None:
        self.enterContext(
            self.settings(
                COMMUNITY_BASE={**settings.COMMUNITY_BASE, "COURSEWORK_DEADLINE_START_AT": ""}
            )
        )

        row = self.row()

        self.assertEqual(row.when.text, "Mon 21 Dec 2026")

    def test_cohort_page_draws_the_calendar_date_and_countdown_for_a_signed_out_visitor(
        self,
    ) -> None:
        response = self.client.get("/courses/timeline-course/2026")

        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        start = html.index("steps-project")
        row = html[start : html.index("</li>", start)]
        self.assertIn("Mon 21 Dec 2026", row)
        self.assertIn(f'href="{self.base_path}"', row)
        self.assertEqual(row.count('class="time-left"'), 1)
        self.assertIn(f'data-deadline="{X.isoformat()}"', row)
        self.assertIn('data-past-tone="muted"', row)
        for text in (
            "Submit by",
            "Peer review by",
            "28 Dec",
            ", 23:00",
            "GMT",
            "status-pill",
        ):
            self.assertNotIn(text, row)


class ConfirmationEmailTimelineTests(TimelineTestBase):
    UPDATE_URL = "https://datatalks.club/courses/timeline-course/2026/project/capstone"

    def context(self) -> dict:
        submission = self.submit()
        return project_confirmation_timeline_context(
            ProjectConfirmationData(
                course=self.cohort,
                project=self.project,
                submission=submission,
                update_url=self.UPDATE_URL,
                profile_url="https://datatalks.club/accounts/settings",
            )
        )

    def test_automated_project_names_the_start_the_count_the_deadline_and_the_page(
        self,
    ) -> None:
        context = self.context()

        self.assertEqual(
            context["update_text"],
            "You can change your submission until the deadline, "
            f"Monday, 21 December 2026, 23:00 UTC: {self.UPDATE_URL}",
        )
        self.assertEqual(
            context["next_steps_text"],
            "Peer review starts after Tuesday, 22 December 2026, 11:00 UTC. "
            "You then review 3 projects on the peer-reviews page "
            "by Monday, 28 December 2026, 23:00 UTC.",
        )
        self.assertEqual(context["reviews_url"], f"{self.UPDATE_URL}/eval")

    def test_dates_use_the_recipients_timezone_with_its_name(self) -> None:
        self.learner.preferred_timezone = "Europe/Berlin"
        self.learner.save(update_fields=["preferred_timezone"])

        context = self.context()

        self.assertIn("Tuesday, 22 December 2026, 12:00 GMT+01:00", context["next_steps_text"])
        self.assertIn("Tuesday, 29 December 2026, 00:00 GMT+01:00", context["next_steps_text"])

    def test_a_save_after_the_deadline_names_the_close_and_not_the_deadline(self) -> None:
        self.at(X + timedelta(hours=1))

        context = self.context()

        self.assertEqual(
            context["update_text"],
            f"Changes are accepted until Tuesday, 22 December 2026, 11:00 UTC: {self.UPDATE_URL}",
        )
        self.assertNotIn("21 December", context["update_text"] + context["next_steps_text"])

    def test_non_automated_project_gets_the_sequence_and_the_link_without_dates(self) -> None:
        self.enterContext(
            self.settings(
                COMMUNITY_BASE={**settings.COMMUNITY_BASE, "COURSEWORK_DEADLINE_START_AT": ""}
            )
        )
        self.at(X + timedelta(hours=1))

        context = self.context()

        self.assertEqual(
            context["update_text"],
            f"You can update your submission while the project is open: {self.UPDATE_URL}",
        )
        self.assertEqual(
            context["next_steps_text"],
            "After course staff close submissions, you review 3 projects on the peer-reviews page.",
        )
        self.assertEqual(context["reviews_url"], f"{self.UPDATE_URL}/eval")
        for text in ("22 December", "28 December", "29 December"):
            self.assertNotIn(text, context["update_text"] + context["next_steps_text"])

    def rendered(self):
        submission = self.submit()
        context = project_confirmation_context(
            ProjectConfirmationData(
                course=self.cohort,
                project=self.project,
                submission=submission,
                update_url=self.UPDATE_URL,
                profile_url="https://datatalks.club/accounts/settings",
            )
        )
        delivery = EmailDelivery(
            template_key="project-submission-confirmation",
            recipient_email="learner@example.test",
        )
        return render_delivery(delivery, context)

    def test_rendered_email_carries_the_same_next_step_in_text_and_html(self) -> None:
        email = self.rendered()

        self.assertEqual(email.subject, "Project submission saved: Capstone")
        for part in (email.plain_text, email.html):
            with self.subTest(html=part is email.html):
                self.assertIn(
                    "Peer review starts after Tuesday, 22 December 2026, 11:00 UTC.", part
                )
                self.assertIn("by Monday, 28 December 2026, 23:00 UTC.", part)
                self.assertIn(f"{self.UPDATE_URL}/eval", part)
                self.assertIn("The project page always shows the current dates.", part)
        self.assertIn(f'href="{self.UPDATE_URL}/eval"', email.html)

    def test_a_delivery_queued_before_the_change_still_renders(self) -> None:
        # Its stored context has none of the new keys; they are optional.
        delivery = EmailDelivery(
            template_key="project-submission-confirmation",
            recipient_email="learner@example.test",
        )
        email = render_delivery(
            delivery,
            {
                "project_title": "Capstone",
                "intro_text": "Your project submission was saved.",
                "update_text": "You can update your submission while the project is open:",
                "update_link_text": "Update your submission",
                "update_url": self.UPDATE_URL,
            },
        )

        self.assertIn("Update your submission", email.plain_text)
        self.assertNotIn("The project page always shows the current dates.", email.plain_text)
        self.assertNotIn("/eval", email.html)
