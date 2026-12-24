"""A scored homework shows each free-form question's expected answer.

The anonymous "Correct answers" view of ML Zoomcamp 2026 homework 1 drew an
empty grey field under "Pandas version": the expected answer was read from the
raw ``correct_answer`` column, which a source-managed question leaves empty
(its answer lives in the encrypted envelope).  The answer is now read through
``resolved_correct_answer``, and a question with no expected value says so in
words instead of drawing an empty field.
"""

from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase
from django.utils import timezone

from courses.models.homework import AnswerTypes, HomeworkState
from courses.tests.homework_view_base import HomeworkDetailViewTestBase
from courses.views.homework_answers import (
    ANY_ANSWER_NOTE,
    NO_EXPECTED_ANSWER_NOTE,
    process_missing_scored_free_form_answer,
)


class MissingScoredFreeFormAnswerTests(SimpleTestCase):
    def question(self, *, resolved, raw="", answer_type=AnswerTypes.EXACT_STRING.value):
        return SimpleNamespace(
            correct_answer=raw,
            answer_type=answer_type,
            resolved_correct_answer=mock.Mock(return_value=resolved),
        )

    def test_expected_answer_comes_from_the_resolved_answer_not_the_raw_column(self):
        result = process_missing_scored_free_form_answer(self.question(resolved="2.2.2", raw=""))

        self.assertEqual(result["text"], "2.2.2")
        self.assertTrue(result["no_answer_submitted"])
        self.assertNotIn("expected_note", result)

    def test_any_answer_question_without_a_value_says_any_answer_counts(self):
        result = process_missing_scored_free_form_answer(
            self.question(resolved="", answer_type=AnswerTypes.ANY.value)
        )

        self.assertEqual(result["text"], "")
        self.assertEqual(result["expected_note"], ANY_ANSWER_NOTE)

    def test_checked_question_without_a_value_says_none_is_published(self):
        result = process_missing_scored_free_form_answer(self.question(resolved=""))

        self.assertEqual(result["expected_note"], NO_EXPECTED_ANSWER_NOTE)


class ScoredHomeworkFreeFormViewTests(HomeworkDetailViewTestBase):
    def setUp(self):
        super().setUp()
        self.homework.state = HomeworkState.SCORED.value
        self.homework.due_date = timezone.now() - timedelta(days=2)
        self.homework.save(update_fields=["state", "due_date"])

    # Correct answers are login-only on every homework page (9272d516), so a
    # signed-in reader who did not submit is the one who sees them.
    def section(self, body, question):
        section = body[body.index(f'id="q{question.id}"') :]
        return section[: section.index("</li>")]

    def test_signed_in_reader_sees_the_expected_value_of_a_checked_question(self):
        body = self.get_homework_response(login=True).content.decode()

        self.assertIn('value="3.14"', self.section(body, self.question5))

    def test_signed_out_reader_sees_no_expected_value(self):
        body = self.get_homework_response().content.decode()

        self.assertNotIn('value="3.14"', self.section(body, self.question5))

    def test_any_answer_question_shows_a_note_instead_of_an_empty_field(self):
        body = self.get_homework_response(login=True).content.decode()

        section = body[body.index(f'id="q{self.question2.id}"') :]
        section = section[: section.index("</li>")]
        self.assertIn(ANY_ANSWER_NOTE, section)
        self.assertNotIn(f'name="answer_{self.question2.id}"', section)
