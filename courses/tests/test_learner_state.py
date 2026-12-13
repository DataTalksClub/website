"""One shared read of a learner's own rows (intake 4f405218, t4331u).

AC2: a signed-in course (family) page renders at most 4 statements and a
cohort page at most 5 when the learner's value is warm, with byte-identical
output to an uncached (rebuilt) render.
AC3: every write path to a row the value holds makes the next render show
it, and a request that wrote never stores the value.
"""

from __future__ import annotations

import re
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache, caches
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from core import db_router
from core.request_cache import bind_request_memo, reset_request_memo
from core.ttl_cache import clear_all_ttl_caches
from courses.models import (
    Cohort,
    Course,
    CourseRegistration,
    Enrollment,
    Homework,
    Project,
    ProjectSubmission,
    Question,
    RegistrationCampaign,
    Submission,
)
from courses.models.homework import Answer, HomeworkState
from courses.services.invite_links import invite_code_for
from courses.services.learner_state import (
    LEARNER_STATE_VERSION,
    bump_learner_for_user,
    get_learner_state,
)
from test_support.course_catalog import make_cohort

User = get_user_model()


def _app_queries(captured: CaptureQueriesContext) -> list[str]:
    return [
        query["sql"]
        for query in captured.captured_queries
        if "django_anonymous_page_cache" not in query["sql"]
    ]


def _reads_of(queries: list[str], table: str) -> int:
    table_read = re.compile(rf'\b(?:FROM|JOIN)\s+"{re.escape(table)}"', re.IGNORECASE)
    return sum(len(table_read.findall(sql)) for sql in queries)


_LEARNER_TABLES = (
    "courses_enrollment",
    "courses_courseregistration",
    "courses_invitecode",
    "courses_submission",
    "courses_projectsubmission",
    "courses_answer",
    "cb_homework_steps_homeworkdraft",
    "courses_unitreadstate",
    "courses_sharedlessonreadstate",
    "accounts_user",
)


def _learner_reads(queries: list[str]) -> list[str]:
    return sorted(
        {table for table in _LEARNER_TABLES for sql in queries if f'FROM "{table}"' in sql}
    )


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class LearnerStateBudgetTests(TestCase):
    """AC2: warm signed-in renders stay within their statement budgets."""

    def setUp(self) -> None:
        super().setUp()
        clear_all_ttl_caches()
        cache.clear()
        self.addCleanup(clear_all_ttl_caches)
        self.addCleanup(cache.clear)

        self.family = Course.objects.create(slug="state-camp", title="State Camp", visible=True)
        self.cohort = make_cohort(self.family, 2026)
        self.homework = Homework.objects.create(
            course=self.cohort,
            slug="hw1",
            title="Homework 1",
            due_date=timezone.now() + timedelta(days=7),
            state=HomeworkState.SCORED.value,
        )
        self.project = Project.objects.create(
            course=self.cohort,
            slug="project",
            title="Project",
            submission_due_date=timezone.now() + timedelta(days=30),
            peer_review_due_date=timezone.now() + timedelta(days=40),
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="state-camp",
            title="State Camp",
            current_course=self.cohort,
            is_active=True,
        )
        self.learner = User.objects.create_user(
            username="state-learner", email="state-learner@example.invalid"
        )
        self.enrollment = Enrollment.objects.create(
            student=self.learner, course=self.cohort, total_score=7
        )
        CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.cohort,
            user=self.learner,
            email=self.learner.email,
            email_normalized=self.learner.email.lower(),
            name="State Learner",
            email_confirmed=True,
            email_confirmation_confirmed_at=timezone.now(),
        )
        invite_code_for(self.learner)
        self.submission = Submission.objects.create(
            homework=self.homework,
            student=self.learner,
            enrollment=self.enrollment,
            total_score=5,
        )
        ProjectSubmission.objects.create(
            project=self.project,
            student=self.learner,
            enrollment=self.enrollment,
            github_link="https://github.com/example/state",
            commit_id="b" * 7,
            total_score=9,
            passed=True,
        )
        self.client.force_login(self.learner)

    def family_url(self) -> str:
        return reverse("course_family", args=[self.family.slug])

    def cohort_url(self) -> str:
        return reverse(
            "cohort",
            kwargs={
                "course_slug": self.family.slug,
                "cohort_identifier": self.cohort.identifier,
            },
        )

    def _measured_get(self, url: str) -> tuple[bytes, list[str]]:
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.get(url).status_code, 200)
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return response.content, _app_queries(captured)

    def test_family_page_runs_at_most_four_statements(self) -> None:
        content, queries = self._measured_get(self.family_url())
        self.assertEqual(_learner_reads(queries), ["accounts_user"])
        self.assertLessEqual(len(queries), 4, queries)
        self.assertIn(b"State Camp", content)

    def test_cohort_page_runs_at_most_five_statements(self) -> None:
        content, queries = self._measured_get(self.cohort_url())
        # The learner's own rows come from the shared value; the two live
        # aggregates (confirmed-invitee and peer-review counts) run only when
        # this cohort needs them.  (No project is peer-reviewing here, so the
        # review join is skipped entirely.)
        self.assertEqual(
            sorted(t for t in _learner_reads(queries) if "session" not in t),
            ["accounts_user", "courses_courseregistration"],
        )
        self.assertLessEqual(len(queries), 5, queries)
        self.assertIn(b"Homework 1", content)

    def test_warm_renders_match_an_uncached_render(self) -> None:
        """The shared value renders byte-identically to a rebuilt one."""

        import re

        def _scrub(content: bytes) -> bytes:
            # CSRF tokens rotate per render; everything else must be identical.
            return re.sub(rb'value="[A-Za-z0-9]{32,}"', b'value=""', content)

        warm_family = self.client.get(self.family_url()).content
        warm_cohort = self.client.get(self.cohort_url()).content
        # Drop every shared entry: the next renders rebuild the value (and
        # the public values) from the database.
        cache.clear()
        clear_all_ttl_caches()
        self.assertEqual(_scrub(self.client.get(self.family_url()).content), _scrub(warm_family))
        self.assertEqual(_scrub(self.client.get(self.cohort_url()).content), _scrub(warm_cohort))

    def test_cold_build_reads_each_learner_table_at_most_once(self) -> None:
        from course_management.mail_payloads import normalized_user_email
        from courses.services.learner_state import _build_state

        question = Question.objects.create(
            homework=self.homework, text="Pick one", question_type="MC"
        )
        Answer.objects.create(
            submission=self.submission, question=question, answer_text="2", is_correct=True
        )
        with CaptureQueriesContext(connection) as captured:
            state = _build_state(self.learner, normalized_user_email(self.learner))
        queries = [q["sql"] for q in captured.captured_queries]
        for table in (
            "courses_enrollment",
            "courses_courseregistration",
            "courses_invitecode",
            "courses_submission",
            "courses_projectsubmission",
            "courses_answer",
            "cb_homework_steps_homeworkdraft",
            "courses_unitreadstate",
            "courses_sharedlessonreadstate",
        ):
            with self.subTest(table=table):
                self.assertEqual(_reads_of(queries, table), 1, queries)
        # Submissions share a statement with answers, and invite codes share one with Slack flags.
        self.assertEqual(len(queries), 8, queries)
        (answer,) = state.answers[self.submission.pk]
        self.assertEqual(
            (answer.question_id, answer.answer_text, answer.is_correct), (question.pk, "2", True)
        )


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class LearnerStateInvalidationTests(TestCase):
    """AC3: every write path to a held row shows on the next render."""

    def setUp(self) -> None:
        super().setUp()
        clear_all_ttl_caches()
        cache.clear()
        self.addCleanup(clear_all_ttl_caches)
        self.addCleanup(cache.clear)

        self.family = Course.objects.create(slug="inv-camp", title="Inv Camp", visible=True)
        self.cohort = make_cohort(self.family, 2026)
        self.homework = Homework.objects.create(
            course=self.cohort,
            slug="hw1",
            title="Homework 1",
            due_date=timezone.now() + timedelta(days=7),
            state=HomeworkState.OPEN.value,
        )
        self.question = Question.objects.create(
            homework=self.homework,
            text="Pick one",
            question_type="MC",
            possible_answers="a\nb\nc",
            correct_answer="2",
            scores_for_correct_answer=1,
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="inv-camp",
            title="Inv Camp",
            current_course=self.cohort,
            is_active=True,
        )
        self.learner = User.objects.create_user(
            username="inv-learner", email="inv-learner@example.invalid"
        )
        self.client.force_login(self.learner)

    def cohort_url(self) -> str:
        return reverse(
            "cohort",
            kwargs={
                "course_slug": self.family.slug,
                "cohort_identifier": self.cohort.identifier,
            },
        )

    def _warm(self) -> bytes:
        self.assertEqual(self.client.get(self.cohort_url()).status_code, 200)
        return self.client.get(self.cohort_url()).content

    def _entry_key(self) -> str:
        return f"learner-state:v{LEARNER_STATE_VERSION}:{self.learner.pk}"

    def test_enrollment_write_shows(self) -> None:
        before = self._warm()
        self.assertNotIn(b"x.test/c.pdf", before)
        Enrollment.objects.create(
            student=self.learner, course=self.cohort, certificate_url="https://x.test/c.pdf"
        )
        self.assertIn(b"https://x.test/c.pdf", self.client.get(self.cohort_url()).content)

    def test_enrollment_score_rescore_shows(self) -> None:
        """A bulk scoring run (no signals) retires the learner's value."""

        from courses.scoring import _persist_scored_homework_submissions

        scored = Homework.objects.create(
            course=self.cohort,
            slug="hw-scored",
            title="Homework Scored",
            due_date=timezone.now() + timedelta(days=7),
            state=HomeworkState.SCORED.value,
        )
        enrollment = Enrollment.objects.create(student=self.learner, course=self.cohort)
        submission = Submission.objects.create(
            homework=scored, student=self.learner, enrollment=enrollment
        )
        self._warm()
        submission.total_score = 42
        submission.questions_score = 42
        _persist_scored_homework_submissions(scored.pk, [submission], [])
        self.assertIn(b"Scored (42)", self.client.get(self.cohort_url()).content)

    def test_registration_write_shows(self) -> None:
        self._warm()
        CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.cohort,
            user=self.learner,
            email=self.learner.email,
            email_normalized=self.learner.email.lower(),
            email_confirmed=True,
        )
        invite_code_for(self.learner)
        self.assertIn(b"?ref=", self.client.get(self.cohort_url()).content)

    def test_email_keyed_registration_shows_for_a_new_account(self) -> None:
        """A registration created by email before the account exists is picked up."""

        CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.cohort,
            user=None,
            email="late-learner@example.invalid",
            email_normalized="late-learner@example.invalid",
            email_confirmed=False,
        )
        late = User.objects.create_user(
            username="late-learner", email="late-learner@example.invalid"
        )
        self.client.force_login(late)
        content = self.client.get(self.cohort_url()).content
        self.assertIn(b"Confirm your email", content)

    def test_registration_confirm_update_shows(self) -> None:
        """The confirm paths' queryset UPDATEs (no signal) retire the value."""

        from courses.registration_confirmation import _confirmed

        registration = CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.cohort,
            user=self.learner,
            email=self.learner.email,
            email_normalized=self.learner.email.lower(),
            email_confirmed=False,
        )
        self.assertIn(b"Confirm your email", self._warm())
        now = timezone.now()
        # What the locked confirm path flips (no ``save()``, no signal), then
        # the shared follow-ups both confirm paths run.
        CourseRegistration.objects.filter(pk=registration.pk).update(
            email_confirmed=True, email_confirmation_confirmed_at=now
        )
        registration.refresh_from_db()
        _confirmed(CourseRegistration, registration, now)
        self.assertNotIn(b"Confirm your email", self.client.get(self.cohort_url()).content)

    def test_invite_code_mint_shows(self) -> None:
        self._warm()
        CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.cohort,
            user=self.learner,
            email=self.learner.email,
            email_normalized=self.learner.email.lower(),
            email_confirmed=True,
        )
        invite_code_for(self.learner)
        self.assertIn(b"?ref=", self.client.get(self.cohort_url()).content)

    def test_submission_write_shows(self) -> None:
        enrollment = Enrollment.objects.create(student=self.learner, course=self.cohort)
        before = self._warm()
        self.assertIn(b"Open", before)
        Submission.objects.create(
            homework=self.homework, student=self.learner, enrollment=enrollment
        )
        self.assertIn(b"Submitted", self.client.get(self.cohort_url()).content)

    def test_project_submission_write_shows(self) -> None:
        from courses.models import Project

        project = Project.objects.create(
            course=self.cohort,
            slug="capstone",
            title="Capstone",
            submission_due_date=timezone.now() + timedelta(days=30),
            peer_review_due_date=timezone.now() + timedelta(days=40),
        )
        enrollment = Enrollment.objects.create(student=self.learner, course=self.cohort)
        before = self._warm()
        self.assertNotIn(b"Submitted", before)
        ProjectSubmission.objects.create(
            project=project,
            student=self.learner,
            enrollment=enrollment,
            github_link="https://github.com/example/cap",
            commit_id="c" * 7,
        )
        self.assertIn(b"Submitted", self.client.get(self.cohort_url()).content)

    def test_draft_save_shows_on_the_homework_page(self) -> None:
        """A draft save (revision-guarded UPDATE, no signal) shows after the view's bump."""

        from community_base.homework_steps.models import HomeworkDraft
        from community_base.homework_steps.services import save_answer
        from community_base.homework_steps.types import Assignment, Option
        from community_base.homework_steps.types import Question as StepQuestion

        from courses.views.homework_steps import question_key

        Enrollment.objects.create(student=self.learner, course=self.cohort)
        homework_url = reverse(
            "cohort_homework",
            kwargs={
                "course_slug": self.family.slug,
                "cohort_identifier": self.cohort.identifier,
                "homework_slug": self.homework.slug,
            },
        )
        assignment = Assignment(
            key=f"dtc:cohort:{self.cohort.pk}:homework:{self.homework.pk}",
            title=self.homework.title,
            questions=(
                StepQuestion(
                    key=question_key(self.question),
                    prompt=self.question.text,
                    type="choice",
                    options=(
                        Option("1", "a"),
                        Option("2", "b"),
                        Option("3", "c"),
                    ),
                ),
            ),
            availability="open",
        )
        draft = HomeworkDraft.objects.create(
            user=self.learner, assignment_key=assignment.key, answers={}, final_fields={}
        )
        self.assertEqual(self.client.get(homework_url).status_code, 200)
        key = question_key(self.question)
        save_answer(
            self.learner,
            assignment,
            question_key=key,
            answer="2",
            revision=draft.revision,
            token=draft.token,
            draft=draft,
        )
        # Exactly what the homework views do after a signal-less draft write.
        bump_learner_for_user(self.learner)
        content = self.client.get(homework_url).content
        self.assertIn(b'value="2"', content)

    def test_unit_read_toggle_shows_in_the_rail(self) -> None:
        from courses.models import CurriculumFormat, Module, Unit
        from courses.services.unit_read_state import set_unit_read_state

        modules_cohort = Cohort.objects.create(
            course=self.family,
            slug="inv-camp-mod",
            identifier="m1",
            year=2027,
            title="Modules",
            curriculum_format=CurriculumFormat.MODULES.value,
            visible=True,
        )
        module = Module.objects.create(
            cohort=modules_cohort,
            slug="mod1",
            title="Mod 1",
            position=1,
            terminal_homework=self.homework,
        )
        Unit.objects.create(module=module, slug="u1", title="Unit 1", position=1)
        url = reverse(
            "cohort_module",
            kwargs={
                "course_slug": self.family.slug,
                "cohort_identifier": modules_cohort.identifier,
                "module_slug": module.slug,
            },
        )
        first = self.client.get(url)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.context["module_rail_read_count"], 0)
        # Mark read through the service: the queryset paths retire the value.
        set_unit_read_state(user=self.learner, module=module, unit=module.units.get(), is_read=True)
        second = self.client.get(url)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.context["module_rail_read_count"], 1)
        set_unit_read_state(
            user=self.learner, module=module, unit=module.units.get(), is_read=False
        )
        third = self.client.get(url)
        self.assertEqual(third.status_code, 200)
        self.assertEqual(third.context["module_rail_read_count"], 0)

    def test_no_store_on_a_request_that_wrote(self) -> None:
        """A request that wrote reads live and stores nothing under the new stamps."""

        self._warm()
        backend = caches["default"]
        before = backend.get(self._entry_key())
        self.assertIsNotNone(before)

        token = bind_request_memo("/some-path")
        wrote_token = db_router._wrote_in_request.set(True)
        try:
            with mock.patch.object(backend, "set", wraps=backend.set) as stored:
                state = get_learner_state(self.learner)
                self.assertIsNotNone(state)
            stored_keys = [call.args[0] for call in stored.call_args_list]
        finally:
            db_router._wrote_in_request.reset(wrote_token)
            reset_request_memo(token)
        self.assertNotIn(self._entry_key(), stored_keys)
        self.assertEqual(backend.get(self._entry_key()), before)

    def test_next_render_after_a_write_rebuilds(self) -> None:
        """The write retired the value: the next render rebuilds and shows it."""

        before = self._warm()
        self.assertNotIn(b"Join the DataTalks.Club Slack", before)
        Enrollment.objects.create(student=self.learner, course=self.cohort)
        after = self.client.get(self.cohort_url()).content
        self.assertIn(b"Join the DataTalks.Club Slack", after)
