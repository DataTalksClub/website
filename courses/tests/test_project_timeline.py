"""Project timeline boundaries and the deadline presentation on project pages."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from community_base.mail.backends.ses_local import RenderedEmail, render_delivery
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
    def hero(self, html: str) -> str:
        start = html.index('data-testid="project-meta"')
        return html[start : html.index("</p>", start)]

    def test_open_project_has_one_due_date_and_the_original_login_notice(self) -> None:
        html = self.page()
        hero = self.hero(html)
        self.assertIn("Due <time", hero)
        self.assertIn('data-local-deadline="date">Mon 21 Dec 2026</time>', hero)
        self.assertEqual(hero.count('class="time-left"'), 1)
        self.assertIn(f'data-deadline="{X.isoformat()}"', hero)
        self.assertIn("Log in to submit this project", html)
        self.assertIn("Submissions are saved only for logged-in students.", html)
        self.assertNotIn("Submit by", html)
        self.assertNotIn("Peer review starts after", html)
        self.assertNotIn("28 Dec 2026", html)
        self.assertNotIn("GMT", hero)

    def test_open_signed_in_has_no_duplicate_deadline_notice(self) -> None:
        self.submit()
        html = self.page(user=self.learner)
        self.assertIn("Update submission", html)
        self.assertNotIn("You can change your submission until", html)
        self.assertNotIn("Peer review starts after", html)

    def test_the_form_stops_offering_changes_at_the_current_cutoff(self) -> None:
        self.submit()
        self.at(C - SECOND)
        while_late = self.page(user=self.learner)
        self.at(C)
        after_close = self.page(user=self.learner)
        self.assertIn("Update submission", while_late)
        self.assertIn("Late submissions are accepted until <time", while_late)
        self.assertIn(f'datetime="{C.isoformat()}"', while_late)
        self.assertNotIn("Update submission", after_close)
        self.assertIn("Submissions closed on <time", after_close)
        self.assertIn("Your submission is shown below and can no longer be changed.", after_close)

    def test_reviewing_submitter_sees_original_review_link_and_one_deadline(self) -> None:
        self.set_state(ProjectState.PEER_REVIEWING)
        self.at(C + SECOND)
        self.submit()
        html = self.page(user=self.learner)
        hero = self.hero(html)
        self.assertIn("Peer review due <time", hero)
        self.assertIn('data-local-deadline="date">Mon 28 Dec 2026</time>', hero)
        self.assertIn(f'data-deadline="{Y.isoformat()}"', hero)
        self.assertIn("Evaluate your peers here.", html)
        self.assertNotIn("Finish your reviews by", html)
        self.assertNotIn("GMT", hero)

    def test_completed_submitter_still_has_the_results_link(self) -> None:
        self.set_state(ProjectState.COMPLETED)
        self.at(R + timedelta(days=1))
        self.submit()
        html = self.page(user=self.learner)
        self.assertIn(f'href="{self.base_path}/results"', html)
        self.assertIn("See your results", html)
        self.assertNotIn("time-left", self.hero(html))

    def test_project_that_has_not_opened_uses_original_opening_notice(self) -> None:
        self.set_state(ProjectState.CLOSED)
        self.assertIn("The submission form opens here before the deadline.", self.page())
        self.project.opens_at = NOW + timedelta(hours=5)
        self.project.save(update_fields=["opens_at"])
        html = self.page()
        self.assertIn("The submission form opens <time", html)
        self.assertIn('data-local-deadline="date">Sun 20 Dec 2026</time>', html)
        self.assertNotIn("Peer reviews are due by", html)

    def test_signed_out_reader_keeps_the_login_action_behind_the_approval_wall(self) -> None:
        self.cohort.requires_registration_approval = True
        self.cohort.save(update_fields=["requires_registration_approval"])
        for moment in (NOW, X + timedelta(hours=1)):
            self.at(moment)
            with self.subTest(moment=moment):
                self.assertIn("Log in to submit this project", self.page())
        self.assertNotIn("Log in to submit this project", self.page(user=self.learner))

    def test_a_project_closed_by_hand_never_says_it_did_not_open(self) -> None:
        self.submit()
        self.set_state(ProjectState.CLOSED)
        self.at(C + timedelta(hours=1))
        html = self.page(user=self.learner)
        self.assertIn("Your submission is shown below and can no longer be changed.", html)
        self.assertNotIn("Submissions are not open yet", html)
        self.assertNotIn("Update submission", html)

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
    def test_unmanaged_deadline_keeps_the_form_open_past_the_deadline(self) -> None:
        self.enterContext(
            self.settings(
                COMMUNITY_BASE={**settings.COMMUNITY_BASE, "COURSEWORK_DEADLINE_START_AT": ""}
            )
        )
        self.at(C + timedelta(days=1))
        html = self.page()
        self.assertIn(
            "The deadline has passed, but this form still accepts late submissions.", html
        )
        self.assertNotIn("Peer review starts after", html)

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
        anonymous = self.client.get(path)
        self.client.force_login(self.learner)
        signed_in = self.client.get(path)
        self.assertContains(signed_in, "practice-mode")
        self.assertNotContains(signed_in, "Log in to submit this project")
        for response in (anonymous, signed_in):
            self.assertNotContains(response, "Peer review starts after")


class PeerReviewsPageBeforeAssignmentTests(TimelineTestBase):
    def test_before_assignment_uses_the_original_undated_notice(self) -> None:
        for moment in (NOW, X + SECOND, C + SECOND):
            self.at(moment)
            with self.subTest(moment=moment):
                html = self.page("/eval")
                self.assertIn(
                    "Peer review opens after submissions close and reviewers are assigned.", html
                )
                self.assertNotIn("Peer review starts after", html)
                self.assertNotIn('data-testid="review-deadline"', html)

    def test_reviewing_page_keeps_its_progress_and_one_review_date(self) -> None:
        self.set_state(ProjectState.PEER_REVIEWING)
        self.at(C + timedelta(hours=1))
        self.assign_reviews(self.submit(), done=1)
        html = self.page("/eval", user=self.learner)
        self.assertIn("Review progress", html)
        self.assertIn("<strong>1 / 3</strong>", html)
        self.assertIn('data-local-deadline="date">Mon 28 Dec 2026</time>', html)
        self.assertIn(f'data-deadline="{Y.isoformat()}"', html)

    def test_after_reviews_close_the_page_keeps_the_original_notice(self) -> None:
        self.set_state(ProjectState.PEER_REVIEWING)
        self.at(R + SECOND)
        self.assign_reviews(self.submit(), done=2)
        html = self.page("/eval", user=self.learner)
        self.assertIn("Peer review form is closed.", html)
        self.assertNotIn("Scoring runs after", html)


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


class ConfirmationEmailPresentationTests(TimelineTestBase):
    UPDATE_URL = "https://datatalks.club/courses/timeline-course/2026/project/capstone"
    UPDATE_TEXT = f"You can update your submission while the project is open: {UPDATE_URL}"

    def context(self) -> dict:
        submission = self.submit()
        return project_confirmation_context(
            ProjectConfirmationData(
                course=self.cohort,
                project=self.project,
                submission=submission,
                update_url=self.UPDATE_URL,
                profile_url="https://datatalks.club/accounts/settings",
            )
        )

    def test_confirmation_keeps_the_deadline_metadata_out_of_the_email_copy(self) -> None:
        context = self.context()

        self.assertEqual(context["project_due_at"], X.isoformat())
        self.assertEqual(context["update_text"], self.UPDATE_TEXT)
        self.assertNotIn("next_steps_text", context)

    def rendered(self) -> RenderedEmail:
        delivery = EmailDelivery(
            template_key="project-submission-confirmation",
            recipient_email="learner@example.test",
        )
        return render_delivery(delivery, self.context())

    def assert_original_confirmation_copy(self, email: RenderedEmail) -> None:
        self.assertEqual(email.subject, "Project submission saved: Capstone")
        for part in (email.plain_text, email.body_html):
            with self.subTest(html=part is email.body_html):
                self.assertIn("You can update your submission while the project is open:", part)
                self.assertIn("Update your submission", part)
                self.assertNotIn("Peer review starts after", part)
                self.assertNotIn("The project page always shows the current dates.", part)
                self.assertNotRegex(part, r"\b\d{1,2}:\d{2}\b|\bGMT\b")
        self.assertIn(f'href="{self.UPDATE_URL}"', email.body_html)
        self.assertNotIn(f"{self.UPDATE_URL}/eval", email.body_html)

    def test_automated_project_email_restores_the_original_copy_in_text_and_html(self) -> None:
        email = self.rendered()

        self.assert_original_confirmation_copy(email)
        self.assertIn("Submitted details:", email.plain_text)

    def test_email_sent_during_the_late_window_uses_the_same_untimed_copy(self) -> None:
        self.at(X + timedelta(hours=1))

        self.assert_original_confirmation_copy(self.rendered())

    def test_a_delivery_queued_before_the_timeline_change_still_renders(self) -> None:
        delivery = EmailDelivery(
            template_key="project-submission-confirmation",
            recipient_email="learner@example.test",
        )
        email = render_delivery(
            delivery,
            {
                "project_title": "Capstone",
                "intro_text": "Your project submission was saved.",
                "update_text": self.UPDATE_TEXT,
                "update_link_text": "Update your submission",
                "update_url": self.UPDATE_URL,
            },
        )

        self.assert_original_confirmation_copy(email)
