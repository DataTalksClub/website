import uuid
from datetime import timedelta
from unittest.mock import patch

from community_base.coursework.answer_crypto import (
    HomeworkAnswerKeyring,
    encrypt_choice_answer,
)
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from courses.homework_question_stats import homework_question_stats
from courses.models import (
    Answer,
    AnswerTypes,
    Cohort,
    Enrollment,
    Homework,
    HomeworkState,
    Question,
    QuestionTypes,
    Submission,
)

User = get_user_model()


class HomeworkQuestionStatsFixture(TestCase):
    def setUp(self):
        self.client = Client()
        self.course = Cohort.objects.create(
            slug="test-course",
            title="Test Course",
            first_homework_scored=True,
        )
        self.homework = Homework.objects.create(
            course=self.course,
            slug="hw1",
            title="Homework 1",
            due_date=timezone.now() + timedelta(days=7),
            state=HomeworkState.SCORED.value,
        )
        self.choice_question = Question.objects.create(
            homework=self.homework,
            text="Pick one",
            question_type=QuestionTypes.MULTIPLE_CHOICE.value,
            answer_type=AnswerTypes.ANY.value,
            possible_answers="Option A\nOption B\nOption C",
            correct_answer="2",
            scores_for_correct_answer=1,
        )
        self.free_form_question = Question.objects.create(
            homework=self.homework,
            text="Type a number",
            question_type=QuestionTypes.FREE_FORM.value,
            answer_type=AnswerTypes.EXACT_STRING.value,
            correct_answer="42",
            scores_for_correct_answer=1,
        )
        self.participation_question = Question.objects.create(
            homework=self.homework,
            text="Any feedback?",
            question_type=QuestionTypes.FREE_FORM.value,
            answer_type=AnswerTypes.ANY.value,
            scores_for_correct_answer=0,
        )

    def create_student_and_submission(self):
        user = User.objects.create_user(
            username=f"user-{User.objects.count()}@test.com",
            email=f"user-{User.objects.count()}@test.com",
            password="12345",
        )
        enrollment = Enrollment.objects.create(student=user, course=self.course)
        submission = Submission.objects.create(
            homework=self.homework,
            student=user,
            enrollment=enrollment,
        )
        return user, submission

    def create_answers(self, choice_index, free_form_text):
        user, submission = self.create_student_and_submission()
        Answer.objects.create(
            submission=submission,
            question=self.choice_question,
            answer_text=str(choice_index),
            is_correct=choice_index == 2,
        )
        Answer.objects.create(
            submission=submission,
            question=self.free_form_question,
            answer_text=free_form_text,
            is_correct=free_form_text == "42",
        )
        Answer.objects.create(
            submission=submission,
            question=self.participation_question,
            answer_text="good",
            is_correct=True,
        )


class HomeworkQuestionStatsTestCase(HomeworkQuestionStatsFixture):
    def test_question_stats_order_and_count(self):
        for _ in range(5):
            self.create_answers(2, "42")
        self.create_answers(1, "99")

        stats = homework_question_stats(self.homework)
        self.assertEqual(len(stats), 3)
        self.assertEqual(stats[0].question_id, self.choice_question.id)
        self.assertEqual(stats[1].question_id, self.free_form_question.id)

    def test_choice_question_distribution(self):
        for _ in range(5):
            self.create_answers(2, "42")
        self.create_answers(1, "99")
        self.create_answers(3, "7")

        stats = homework_question_stats(self.homework)
        choice_stat = stats[0]
        self.assertEqual(choice_stat.total, 7)
        self.assertEqual(choice_stat.correct, 5)
        self.assertEqual(choice_stat.pct_correct, 71.4)
        self.assertIsNotNone(choice_stat.choice_options)

        options = {o.index: o for o in choice_stat.choice_options}
        self.assertEqual(options[1].count, 1)
        self.assertEqual(options[2].count, 5)
        self.assertEqual(options[2].is_correct, True)
        self.assertEqual(options[1].is_correct, False)
        self.assertEqual(options[2].pct, 71.4)

    def test_free_form_question_distribution(self):
        for _ in range(5):
            self.create_answers(2, "42")
        self.create_answers(2, "99")

        stats = homework_question_stats(self.homework)
        ff_stat = stats[1]
        self.assertEqual(ff_stat.total, 6)
        self.assertEqual(ff_stat.correct, 5)
        self.assertEqual(ff_stat.pct_correct, 83.3)
        self.assertIsNone(ff_stat.choice_options)
        self.assertIsNotNone(ff_stat.free_form_values)

        values = dict(ff_stat.free_form_values)
        self.assertEqual(values["42"], 5)
        self.assertEqual(values["99"], 1)

    def test_question_with_no_answers(self):
        stats = homework_question_stats(self.homework)
        choice_stat = stats[0]
        self.assertEqual(choice_stat.total, 0)
        self.assertEqual(choice_stat.correct, 0)
        self.assertIsNone(choice_stat.pct_correct)
        self.assertEqual(choice_stat.choice_options[0].count, 0)
        self.assertEqual(choice_stat.choice_options[0].pct, 0.0)

    def test_stats_page_renders_question_breakdown(self):
        for _ in range(3):
            self.create_answers(2, "42")
        self.create_answers(1, "99")

        url = reverse(
            "cohort_homework_statistics",
            args=[self.course.course.slug, self.course.identifier, self.homework.slug],
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Question breakdown")
        self.assertContains(response, "Pick one")
        self.assertContains(response, "Type a number")
        self.assertContains(response, "Option B")
        question_stats = response.context["question_stats"]
        self.assertEqual(len(question_stats), 3)

    def test_stats_page_preserves_zero_min_and_max_scores(self):
        """A real zero is a score, not a missing value (issue #144).

        The design system port (issue #179) writes each figure once, in the one
        score-distribution table that reshapes, instead of the copied page's
        separate desktop and phone copies of the same numbers; the six zeros
        are the min and max of the three score rows.
        """

        for _ in range(3):
            _, submission = self.create_student_and_submission()
            submission.questions_score = 0
            submission.learning_in_public_score = 0
            submission.total_score = 0
            submission.save()

        url = reverse(
            "cohort_homework_statistics",
            args=[self.course.course.slug, self.course.identifier, self.homework.slug],
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            '<td class="stats-numeric">0</td>',
            count=6,
        )


@override_settings(
    COURSE_HOMEWORK_ANSWER_KEYRING="",
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
)
class MissingAnswerKeyStatsTestCase(HomeworkQuestionStatsFixture):
    """A source-managed question whose key is not deployed (intake 920284be).

    LLM Zoomcamp 2026 homework-01/03 carried an encrypted choice question while no
    keyring was configured, and the public stats page answered 500.
    """

    def setUp(self):
        super().setUp()
        cache.clear()
        self.encrypted_question = Question.objects.create(
            homework=self.homework,
            text="Encrypted pick",
            question_type=QuestionTypes.MULTIPLE_CHOICE.value,
            answer_type=AnswerTypes.ANY.value,
            possible_answers="Red\nBlue",
            source_content_id=uuid.uuid4(),
            source_path="cohorts/2026/homework/01/homework.yaml",
            source_commit_sha="a" * 40,
            source_checksum="b" * 64,
            source_question_id="encrypted-pick",
            source_option_ids=["red", "blue"],
            answer_envelope=encrypt_choice_answer(
                ["blue"],
                course_slug=self.course.course.slug,
                homework_slug=self.homework.slug,
                question_id="encrypted-pick",
                keyring=HomeworkAnswerKeyring(
                    active_key_id="undeployed", keys={"undeployed": b"k" * 32}
                ),
            ),
            scores_for_correct_answer=1,
        )
        self.url = reverse(
            "cohort_homework_statistics",
            args=[self.course.course.slug, self.course.identifier, self.homework.slug],
        )

    @patch("core.operator_alerts.notify_operator_alert")
    def test_stats_page_degrades_and_reports_the_missing_key(self, alert):
        self.create_answers(2, "42")
        # Correct answers are login-only, so the marked key is read signed in.
        self.client.force_login(
            get_user_model().objects.create_user(
                username="stats-reader", email="stats-reader@example.invalid"
            )
        )

        with self.assertLogs("courses.homework_answer_resolution", "ERROR") as logs:
            response = self.client.get(self.url)
            second = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertContains(
            response, "The correct answer for this question is not available right now."
        )
        stat = next(
            q
            for q in response.context["question_stats"]
            if q.question_id == self.encrypted_question.id
        )
        self.assertTrue(stat.answer_key_unavailable)
        self.assertEqual([o.label for o in stat.choice_options], ["Red", "Blue"])
        self.assertFalse(any(o.is_correct for o in stat.choice_options))
        # The other questions keep their full statistics.
        choice = response.context["question_stats"][0]
        self.assertFalse(choice.answer_key_unavailable)
        self.assertTrue(choice.choice_options[1].is_correct)

        # Every hit is an ERROR log event; the routed alert is sent once per window.
        events = [r for r in logs.records if r.getMessage() == "homework_answer_key_unavailable"]
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].question_id, self.encrypted_question.id)
        self.assertEqual(events[0].error_class, "HomeworkAnswerKeyUnavailable")
        alert.assert_called_once_with(
            "homework_answer_key_unavailable",
            {"question_id": self.encrypted_question.id, "homework_id": self.homework.id},
        )
        self.assertNotIn("blue", " ".join(r.getMessage() for r in logs.records))

    @patch("core.operator_alerts.notify_operator_alert")
    def test_a_degraded_page_is_never_stored_in_the_shared_stats_cache(self, _alert):
        """Intake a3e1ee17: the stats page is a shared entry per homework, but a
        page built without an answer key is served once and not kept, so the
        key coming back (configuration, no database write) shows at once."""
        self.create_answers(2, "42")

        with self.assertLogs("courses.homework_answer_resolution", "ERROR"):
            self.client.get(self.url)
            with CaptureQueriesContext(connection) as second:
                response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        answer_reads = [q for q in second if 'FROM "courses_answer"' in q["sql"]]
        self.assertEqual(len(answer_reads), 1)

    def test_a_complete_page_is_served_from_the_shared_stats_cache(self):
        self.encrypted_question.delete()
        self.create_answers(2, "42")
        self.client.get(self.url)

        with CaptureQueriesContext(connection) as second:
            response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertFalse([q for q in second if 'FROM "courses_answer"' in q["sql"]])

    @patch("core.operator_alerts.notify_operator_alert", side_effect=RuntimeError("down"))
    def test_a_failed_alert_still_renders_the_page(self, _alert):
        with self.assertLogs("courses.homework_answer_resolution", "ERROR") as logs:
            response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "homework_answer_key_unavailable_alert_failed",
            [r.getMessage() for r in logs.records],
        )
