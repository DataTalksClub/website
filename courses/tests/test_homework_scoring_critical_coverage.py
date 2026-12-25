"""Edges of homework scoring that no other test pins.

Three areas, in the order the classes appear:

* answer types: what each question/answer type accepts for credit, at the
  ``is_answer_correct`` boundary the scorer uses;
* rescoring: the guards of ``score_homework_submissions``, and what a forced
  second run does to submissions, enrollment totals and leaderboard positions;
* the soft close: which submits are accepted after the due date, how late
  answers are scored, and what the deadline sweep does with them.

The owner's authoring doctrine is that a computed number is always asked as a
multiple-choice question and that a free-form (text) question gives the point
for any non-empty answer.  Tests decorated with ``expectedFailure`` state that
doctrine against scorer behaviour that currently differs; each carries a
comment naming the difference.  Every other test pins current behaviour.
"""

import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from community_base.coursework.deadlines import DeadlineStage, close_due_deadlines
from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from courses.homework_answer_checks import is_answer_correct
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
    User,
)
from courses.models.cohort import Course, DeliveryMode
from courses.scoring import HomeworkScoringStatus, score_homework_submissions
from courses.services.deadline_automation import DeadlineBackend
from courses.services.deadline_availability import homework_accepting_submissions
from courses.tests.homework_submission_validation_base import (
    HomeworkSubmissionValidationBase,
)

from .scoring_base import HomeworkScoringBase, fetch_fresh
from .util import join_possible_answers

FREE_FORM_TYPES = (QuestionTypes.FREE_FORM.value, QuestionTypes.FREE_FORM_LONG.value)
CLOSED_MESSAGE = "This homework is not open for submissions."


def free_form(answer_type: str | None, key: str = "", question_type: str = "FF") -> Question:
    return Question(
        text="Free form", question_type=question_type, answer_type=answer_type, correct_answer=key
    )


def choice(question_type: str, key: str | None, answer_type: str | None = None) -> Question:
    return Question(
        text="Choice",
        question_type=question_type,
        answer_type=answer_type,
        possible_answers=join_possible_answers(["a", "b", "c", "d"]),
        correct_answer=key,
    )


def graded(question: Question, answer_text: str | None) -> bool:
    return is_answer_correct(question, Answer(question=question, answer_text=answer_text))


class FreeFormAnswerTypeTests(SimpleTestCase):
    def test_any_gives_the_point_for_every_non_empty_text_whatever_key_is_stored(self) -> None:
        # A converted numeric question keeps its old key ("0.81"): the key must
        # never be compared, for the short and the long text field alike.
        answers = ("0.75", "0", ".", "0,533", "  padded  ", '{"accuracy": 0.81}', "line\nline")
        for question_type in FREE_FORM_TYPES:
            question = free_form(AnswerTypes.ANY.value, "0.81", question_type)
            for answer_text in answers:
                with self.subTest(question_type=question_type, answer_text=answer_text):
                    self.assertTrue(graded(question, answer_text))

    def test_any_gives_nothing_for_a_blank_long_answer(self) -> None:
        question = free_form(AnswerTypes.ANY.value, "", QuestionTypes.FREE_FORM_LONG.value)
        for blank in (None, "", "   ", "\n\t "):
            with self.subTest(blank=blank):
                self.assertFalse(graded(question, blank))

    def test_exact_string_ignores_case_and_outer_whitespace_only(self) -> None:
        question = free_form(AnswerTypes.EXACT_STRING.value, "  New York ")
        answer_text: str | None
        for answer_text in ("new york", "NEW YORK", "\tNew York\n"):
            with self.subTest(accepted=answer_text):
                self.assertTrue(graded(question, answer_text))
        for answer_text in ("new  york", "newyork", "New York.", "New York City", "", None):
            with self.subTest(rejected=answer_text):
                self.assertFalse(graded(question, answer_text))

    def test_contains_string_is_case_insensitive_and_needs_the_key_inside_the_answer(self) -> None:
        question = free_form(AnswerTypes.CONTAINS_STRING.value, "Python")
        self.assertTrue(graded(question, "i used PYTHON for it"))
        for answer_text in ("Pyth on", "", "   ", None):
            with self.subTest(rejected=answer_text):
                self.assertFalse(graded(question, answer_text))

    # Doctrine: a text question gives the point for any non-empty answer, and a
    # number is never matched as text.  The scorer still supports the
    # "Exact String" answer type and compares a numeric key character by
    # character: "15.0" and a full sentence both lose against the key "15".
    @unittest.expectedFailure
    def test_doctrine_numeric_key_on_an_exact_string_question_is_not_matched_strictly(
        self,
    ) -> None:
        question = free_form(AnswerTypes.EXACT_STRING.value, "15")
        self.assertTrue(graded(question, "15.0"))
        self.assertTrue(graded(question, "The answer is 15"))

    # Doctrine: any non-empty text earns the point.  ``answer_type`` is optional
    # on the model (blank and null are allowed); a text question saved without
    # one gives no point to anybody, not even for the stored key itself.
    @unittest.expectedFailure
    def test_doctrine_text_question_without_an_answer_type_still_gives_the_point(self) -> None:
        for answer_type in (None, ""):
            with self.subTest(answer_type=answer_type):
                self.assertTrue(graded(free_form(answer_type, "paris"), "paris"))


class ChoiceAnswerTypeTests(SimpleTestCase):
    def test_multiple_choice_with_several_accepted_options_takes_any_one_of_them(self) -> None:
        question = choice(QuestionTypes.MULTIPLE_CHOICE.value, "1,3")
        self.assertTrue(graded(question, "1"))
        self.assertTrue(graded(question, "3"))
        for answer_text in ("2", "4", "99", "0", "", None):
            with self.subTest(rejected=answer_text):
                self.assertFalse(graded(question, answer_text))

    def test_checkboxes_need_exactly_the_keyed_set_in_any_order(self) -> None:
        question = choice(QuestionTypes.CHECKBOXES.value, "1,3,4")
        answer_text: str | None
        for answer_text in ("4,3,1", "1,1,3,4", " 1,3,4 "):
            with self.subTest(accepted=answer_text):
                self.assertTrue(graded(question, answer_text))
        for answer_text in ("1,2,3,4", "1", "3,4", "", None):
            with self.subTest(rejected=answer_text):
                self.assertFalse(graded(question, answer_text))

    def test_checkbox_key_with_blank_segments_and_spaces_is_still_read(self) -> None:
        question = choice(QuestionTypes.CHECKBOXES.value, ",1, 3 ,4,")
        self.assertTrue(graded(question, "1,3,4"))
        self.assertFalse(graded(question, "1,3"))

    def test_keyed_choice_question_marked_any_is_still_graded_by_its_key(self) -> None:
        question = choice(QuestionTypes.CHECKBOXES.value, "1,2", AnswerTypes.ANY.value)
        self.assertTrue(graded(question, "2,1"))
        self.assertFalse(graded(question, "1"))
        self.assertFalse(graded(question, None))

    # A choice question with answer type Any and no key is an ungraded survey.
    # A text question of type Any gives nothing for a blank answer; the survey
    # gives its points to a learner who selected nothing at all (every
    # submission stores an Answer row with a null text for a skipped question).
    @unittest.expectedFailure
    def test_unkeyed_choice_survey_gives_nothing_for_no_selection(self) -> None:
        for question_type in (QuestionTypes.MULTIPLE_CHOICE.value, QuestionTypes.CHECKBOXES.value):
            question = choice(question_type, "", AnswerTypes.ANY.value)
            for blank in (None, ""):
                with self.subTest(question_type=question_type, blank=blank):
                    self.assertFalse(graded(question, blank))

    def test_choice_answer_that_is_not_an_option_number_raises(self) -> None:
        # The checks parse the stored text with ``int``; nothing catches it.
        for question_type, answer_text in (
            (QuestionTypes.MULTIPLE_CHOICE.value, "abc"),
            (QuestionTypes.MULTIPLE_CHOICE.value, "1,2"),
            (QuestionTypes.CHECKBOXES.value, "1,abc"),
            (QuestionTypes.CHECKBOXES.value, "1,"),
        ):
            with self.subTest(question_type=question_type, answer_text=answer_text):
                with self.assertRaises(ValueError):
                    graded(choice(question_type, "1"), answer_text)


class HomeworkRescoringTests(HomeworkScoringBase):
    ANSWERS_1 = ["paris", "15", "oxygen", "2", "2", "1,3"]
    SCORE_1 = 1 + 10 + 0 + 1000 + 0 + 0
    ANSWERS_2 = ["london", "20", "nitrogen", "1", "1", "1,3,4"]
    SCORE_2 = 0 + 0 + 100 + 0 + 10000 + 100000

    def submit(
        self, student: AbstractBaseUser, enrollment: Enrollment, answers: list[str]
    ) -> Submission:
        submission = self.create_submission(student, enrollment)
        self.create_answers(submission, answers)
        return submission

    def score(self, *, force: bool = False) -> None:
        status, message = score_homework_submissions(self.homework.id, force=force)
        self.assertEqual(status, HomeworkScoringStatus.OK, message)

    def snapshot(self) -> dict[str, list[tuple[int | None, ...]]]:
        return {
            "submissions": list(
                Submission.objects.order_by("pk").values_list(
                    "pk", "questions_score", "learning_in_public_score", "faq_score", "total_score"
                )
            ),
            "answers": list(Answer.objects.order_by("pk").values_list("pk", "is_correct")),
            "enrollments": list(
                Enrollment.objects.order_by("pk").values_list(
                    "pk", "total_score", "position_on_leaderboard"
                )
            ),
        }

    def test_scoring_is_refused_while_the_due_date_is_ahead(self) -> None:
        submission = self.submit(self.student1, self.enrollment1, self.ANSWERS_1)
        self.homework.due_date = timezone.now() + timedelta(minutes=5)
        self.homework.save(update_fields=["due_date"])

        status, message = score_homework_submissions(self.homework.id, force=True)

        self.assertEqual(status, HomeworkScoringStatus.FAIL)
        self.assertIn("is in the future", message)
        self.assertEqual(fetch_fresh(self.homework).state, HomeworkState.OPEN.value)
        self.assertEqual(fetch_fresh(submission).total_score, 0)
        self.assertFalse(Answer.objects.filter(is_correct=True).exists())

    def test_second_run_without_force_is_refused_and_keeps_the_first_result(self) -> None:
        submission = self.submit(self.student1, self.enrollment1, self.ANSWERS_1)
        self.score()
        question = self.questions[0]
        question.correct_answer = "berlin"
        question.save()

        status, message = score_homework_submissions(self.homework.id)

        self.assertEqual(status, HomeworkScoringStatus.FAIL)
        self.assertIn("is already scored", message)
        self.assertEqual(fetch_fresh(submission).total_score, self.SCORE_1)
        self.assert_enrollment_total_score(self.enrollment1, self.SCORE_1)
        self.assertEqual(fetch_fresh(self.homework).state, HomeworkState.SCORED.value)

    def test_forced_rescore_of_unchanged_data_changes_nothing(self) -> None:
        first = self.submit(self.student1, self.enrollment1, self.ANSWERS_1)
        self.add_extra_submission_fields(first)
        self.submit(self.student2, self.enrollment2, self.ANSWERS_2)
        self.score()
        before = self.snapshot()
        self.assertEqual(fetch_fresh(first).total_score, self.SCORE_1 + 3 + 1)

        self.score(force=True)
        self.score(force=True)

        self.assertEqual(self.snapshot(), before)
        self.assertEqual(fetch_fresh(self.homework).state, HomeworkState.SCORED.value)

    def test_forced_rescore_applies_a_changed_key_in_both_directions(self) -> None:
        first = self.submit(self.student1, self.enrollment1, self.ANSWERS_1)
        second = self.submit(self.student2, self.enrollment2, self.ANSWERS_2)
        self.score()
        self.assertEqual(fetch_fresh(self.enrollment2).position_on_leaderboard, 1)
        self.assertEqual(fetch_fresh(self.enrollment1).position_on_leaderboard, 2)

        # The checkbox key was wrong: the set student 1 selected is the right one.
        checkbox = self.questions[5]
        checkbox.correct_answer = "1,3"
        checkbox.save()
        self.score(force=True)

        self.assert_submission_scores(fetch_fresh(first), self.SCORE_1 + 100000)
        self.assert_submission_scores(fetch_fresh(second), self.SCORE_2 - 100000)
        self.assertTrue(Answer.objects.get(submission=first, question=checkbox).is_correct)
        self.assertFalse(Answer.objects.get(submission=second, question=checkbox).is_correct)
        self.assert_enrollment_total_score(self.enrollment1, self.SCORE_1 + 100000)
        self.assert_enrollment_total_score(self.enrollment2, self.SCORE_2 - 100000)
        self.assertEqual(fetch_fresh(self.enrollment1).position_on_leaderboard, 1)
        self.assertEqual(fetch_fresh(self.enrollment2).position_on_leaderboard, 2)

    def test_forced_rescore_picks_up_edited_new_and_deleted_submissions(self) -> None:
        first = self.submit(self.student1, self.enrollment1, self.ANSWERS_1)
        second = self.submit(self.student2, self.enrollment2, self.ANSWERS_2)
        self.score()

        Answer.objects.filter(submission=first, question=self.questions[2]).update(
            answer_text="Nitrogen"
        )
        third = self.submit(self.student3, self.enrollment3, self.ANSWERS_2)
        # A submission without any answer row still counts its bonus fields.
        bare = self.create_submission(self.student4, self.enrollment4)
        bare.learning_in_public_links = ["https://example.com/post-1", "https://example.com/post-2"]
        bare.save()
        second.delete()
        self.score(force=True)

        self.assert_submission_scores(fetch_fresh(first), self.SCORE_1 + 100)
        self.assert_submission_scores(fetch_fresh(third), self.SCORE_2)
        bare = fetch_fresh(bare)
        self.assertEqual((bare.questions_score, bare.total_score), (0, 2))
        self.assert_enrollment_total_score(self.enrollment1, self.SCORE_1 + 100)
        self.assert_enrollment_total_score(self.enrollment2, 0)
        self.assert_enrollment_total_score(self.enrollment3, self.SCORE_2)
        self.assert_enrollment_total_score(self.enrollment4, 2)
        positions = {
            enrollment.pk: enrollment.position_on_leaderboard
            for enrollment in Enrollment.objects.filter(course=self.course)
        }
        self.assertEqual(positions[self.enrollment3.pk], 1)
        self.assertEqual(positions[self.enrollment1.pk], 2)
        self.assertEqual(positions[self.enrollment4.pk], 3)

    def test_rescoring_one_homework_keeps_the_other_homework_in_the_course_total(self) -> None:
        self.submit(self.student1, self.enrollment1, self.ANSWERS_1)
        self.score()
        other = Homework.objects.create(
            course=self.course,
            slug="second-homework",
            title="Second Homework",
            due_date=timezone.now() - timedelta(hours=1),
        )
        other_question = Question.objects.create(
            homework=other,
            text="Pick b",
            question_type=QuestionTypes.MULTIPLE_CHOICE.value,
            possible_answers=join_possible_answers(["a", "b"]),
            correct_answer="2",
            scores_for_correct_answer=7,
        )
        other_submission = Submission.objects.create(
            homework=other, student=self.student1, enrollment=self.enrollment1
        )
        Answer.objects.create(submission=other_submission, question=other_question, answer_text="2")
        status, message = score_homework_submissions(str(other.id))
        self.assertEqual(status, HomeworkScoringStatus.OK, message)
        self.assert_enrollment_total_score(self.enrollment1, self.SCORE_1 + 7)

        self.score(force=True)
        self.score(force=True)

        self.assert_enrollment_total_score(self.enrollment1, self.SCORE_1 + 7)
        self.assertEqual(fetch_fresh(other_submission).total_score, 7)

    def rescore_after_removing_the_bonus_links(self) -> Submission:
        submission = self.submit(self.student1, self.enrollment1, self.ANSWERS_1)
        self.add_extra_submission_fields(submission)
        self.score()
        submission = fetch_fresh(submission)
        self.assertEqual(
            (submission.learning_in_public_score, submission.faq_score, submission.total_score),
            (3, 1, self.SCORE_1 + 4),
        )

        submission.learning_in_public_links = []
        submission.faq_contribution_url = ""
        submission.save()
        self.score(force=True)
        return fetch_fresh(submission)

    def test_forced_rescore_drops_removed_bonus_links_from_the_totals(self) -> None:
        submission = self.rescore_after_removing_the_bonus_links()

        self.assertEqual(submission.total_score, self.SCORE_1)
        self.assert_enrollment_total_score(self.enrollment1, self.SCORE_1)

    # The total drops, but ``update_learning_in_public_score`` and
    # ``update_faq_score`` only ever write a positive value: the component
    # fields keep the 3 and the 1 of the first run, so the stored breakdown no
    # longer adds up to the stored total (1011 != 1011 + 3 + 1).
    @unittest.expectedFailure
    def test_forced_rescore_resets_the_bonus_components_of_removed_links(self) -> None:
        submission = self.rescore_after_removing_the_bonus_links()

        self.assertEqual((submission.learning_in_public_score, submission.faq_score), (0, 0))
        self.assertEqual(
            submission.total_score,
            submission.questions_score + submission.learning_in_public_score + submission.faq_score,
        )


class LateHomeworkSubmissionTests(HomeworkSubmissionValidationBase):
    def unmanaged_deadlines(self) -> None:
        self.managed_deadlines_from(None)

    def managed_deadlines_from(self, start: datetime | None) -> None:
        config = {
            **settings.COMMUNITY_BASE,
            "COURSEWORK_DEADLINE_START_AT": start.isoformat() if start else "",
        }
        self.enterContext(self.settings(COMMUNITY_BASE=config))

    def due(self, ago: timedelta) -> None:
        self.homework.due_date = timezone.now() - ago
        self.homework.save(update_fields=["due_date"])

    def stored_answers(self) -> dict[int, str | None]:
        return dict(
            Answer.objects.filter(submission__student=self.user).values_list(
                "question_id", "answer_text"
            )
        )

    def test_open_homework_without_a_managed_deadline_takes_late_work_and_scores_it_in_full(
        self,
    ) -> None:
        self.unmanaged_deadlines()
        self.due(timedelta(days=30))

        created = self.post_homework(self.answer_post_data(), follow=True)
        self.assertNotContains(created, CLOSED_MESSAGE)
        self.assertEqual(self.stored_answers()[self.question4.id], "1")
        updated = self.post_homework(self.updated_answer_post_data(), follow=True)
        self.assertNotContains(updated, CLOSED_MESSAGE)

        self.assertEqual(Submission.objects.filter(homework=self.homework).count(), 1)
        status, message = score_homework_submissions(self.homework.id)
        self.assertEqual(status, HomeworkScoringStatus.OK, message)
        submission = self.get_saved_submission()
        # Questions 1-4 are right in the updated post; there is no late penalty.
        self.assertEqual((submission.questions_score, submission.total_score), (4, 4))
        self.assertEqual(Enrollment.objects.get(student=self.user).total_score, 4)

    def test_managed_deadline_takes_work_inside_the_grace_and_cannot_be_scored_until_it_ends(
        self,
    ) -> None:
        self.managed_deadlines_from(timezone.now() - timedelta(days=10))
        self.due(timedelta(hours=11, minutes=55))

        response = self.post_homework(self.updated_answer_post_data(), follow=True)

        self.assertNotContains(response, CLOSED_MESSAGE)
        submission = self.get_saved_submission()
        self.assertEqual(self.stored_answers()[self.question4.id], "3")
        status, message = score_homework_submissions(self.homework.id)
        self.assertEqual(status, HomeworkScoringStatus.FAIL)
        self.assertIn("is in the future", message)
        self.assertEqual(fetch_fresh(self.homework).state, HomeworkState.OPEN.value)
        self.assertEqual(fetch_fresh(submission).total_score, 0)

    def test_update_after_the_grace_is_refused_and_the_saved_answers_stay(self) -> None:
        self.managed_deadlines_from(timezone.now() - timedelta(days=10))
        self.post_homework(self.answer_post_data())
        before = self.stored_answers()
        submitted_at = self.get_saved_submission().submitted_at
        self.due(timedelta(hours=12, minutes=1))

        response = self.post_homework(self.updated_answer_post_data(), follow=True)

        self.assertRedirects(response, self.homework_url())
        self.assertContains(response, CLOSED_MESSAGE)
        self.assertEqual(self.stored_answers(), before)
        self.assertEqual(self.get_saved_submission().submitted_at, submitted_at)

    def test_post_to_a_scored_homework_is_refused_and_the_scored_result_stays(self) -> None:
        self.unmanaged_deadlines()
        self.post_homework(self.answer_post_data())
        self.due(timedelta(hours=1))
        status, message = score_homework_submissions(self.homework.id)
        self.assertEqual(status, HomeworkScoringStatus.OK, message)
        before = self.stored_answers()
        score_before = self.get_saved_submission().total_score
        self.assertEqual(score_before, 3)

        response = self.post_homework(self.updated_answer_post_data(), follow=True)

        self.assertRedirects(response, self.homework_url())
        self.assertContains(response, CLOSED_MESSAGE)
        self.assertEqual(self.stored_answers(), before)
        self.assertEqual(self.get_saved_submission().total_score, score_before)
        self.assertEqual(Submission.objects.filter(homework=self.homework).count(), 1)

    def test_self_paced_cohort_keeps_accepting_after_the_grace_until_it_is_scored_or_closed(
        self,
    ) -> None:
        self.managed_deadlines_from(timezone.now() - timedelta(days=10))
        self.due(timedelta(days=3))
        self.assertFalse(homework_accepting_submissions(self.homework))

        self.course.delivery_mode = DeliveryMode.SELF_PACED
        self.course.save(update_fields=["delivery_mode"])
        self.homework.refresh_from_db()

        self.assertTrue(homework_accepting_submissions(self.homework))
        for state in (HomeworkState.SCORED, HomeworkState.CLOSED):
            with self.subTest(state=state):
                self.homework.state = state.value
                self.assertFalse(homework_accepting_submissions(self.homework))

    def test_post_with_a_choice_value_that_is_not_an_option_number_is_stored_as_sent(self) -> None:
        self.unmanaged_deadlines()

        self.post_homework({f"answer_{self.question1.id}": ["abc"]})

        self.assertEqual(self.stored_answers()[self.question1.id], "abc")

    # A learner can post any text as a choice answer (previous test).  The
    # scorer parses it with ``int`` and the ValueError aborts the scoring of the
    # whole homework, so one malformed row keeps every learner unscored.
    @unittest.expectedFailure
    def test_one_malformed_choice_answer_does_not_abort_scoring_for_everyone(self) -> None:
        self.unmanaged_deadlines()
        self.post_homework({f"answer_{self.question1.id}": ["abc"]})
        self.due(timedelta(hours=1))

        status, message = score_homework_submissions(self.homework.id)

        self.assertEqual(status, HomeworkScoringStatus.OK, message)
        self.assertEqual(fetch_fresh(self.homework).state, HomeworkState.SCORED.value)


NOW = datetime(2026, 12, 12, 12, tzinfo=UTC)
GRACE_CUTOFF = NOW - timedelta(hours=12)


class DeadlineSweepScoringTests(TestCase):
    def setUp(self) -> None:
        config = {
            **settings.COMMUNITY_BASE,
            "COURSEWORK_DEADLINE_START_AT": (NOW - timedelta(days=2)).isoformat(),
            "JOBS_BACKEND": "sync",
            "JOBS_PARALLEL_HANDLERS": ("coursework.deadline_action",),
        }
        self.enterContext(self.settings(COMMUNITY_BASE=config))
        self.enterContext(patch("django.utils.timezone.now", return_value=NOW))
        family = Course.objects.create(slug="sweep-course", title="Sweep course")
        self.cohort = Cohort.objects.create(
            course=family, slug="sweep-course-2026", title="Sweep course", year=2026
        )
        self.homework = Homework.objects.create(
            course=self.cohort, slug="due", title="Due", due_date=GRACE_CUTOFF
        )
        self.question = Question.objects.create(
            homework=self.homework,
            text="Pick b",
            question_type=QuestionTypes.MULTIPLE_CHOICE.value,
            possible_answers=join_possible_answers(["a", "b"]),
            correct_answer="2",
            scores_for_correct_answer=3,
        )
        self.text_question = Question.objects.create(
            homework=self.homework,
            text="Share a link",
            question_type=QuestionTypes.FREE_FORM.value,
            answer_type=AnswerTypes.ANY.value,
            scores_for_correct_answer=2,
        )

    def submit(self, name: str, choice_answer: str | None, text_answer: str | None) -> Submission:
        student = User.objects.create_user(username=name, email=f"{name}@example.test")
        enrollment = Enrollment.objects.create(student=student, course=self.cohort)
        # Saved 11 hours after the published deadline: inside the grace.
        submission = Submission.objects.create(
            homework=self.homework,
            student=student,
            enrollment=enrollment,
            submitted_at=GRACE_CUTOFF + timedelta(hours=11),
        )
        Answer.objects.create(
            submission=submission, question=self.question, answer_text=choice_answer
        )
        Answer.objects.create(
            submission=submission, question=self.text_question, answer_text=text_answer
        )
        return submission

    def test_sweep_scores_work_saved_inside_the_grace_and_ranks_the_learners(self) -> None:
        full = self.submit("full", "2", "https://example.com/notebook")
        partial = self.submit("partial", "1", "anything at all")
        blank = self.submit("blank", None, "   ")

        self.assertEqual(close_due_deadlines()[DeadlineStage.HOMEWORK], 1)

        self.assertEqual(fetch_fresh(self.homework).state, HomeworkState.SCORED.value)
        scores = {
            submission.student.username: (
                fetch_fresh(submission).total_score,
                fetch_fresh(submission.enrollment).total_score,
                fetch_fresh(submission.enrollment).position_on_leaderboard,
            )
            for submission in (full, partial, blank)
        }
        self.assertEqual(scores, {"full": (5, 5, 1), "partial": (2, 2, 2), "blank": (0, 0, 3)})
        self.assertTrue(fetch_fresh(self.cohort).first_homework_scored)

    def test_due_homework_with_an_unkeyed_question_stays_open_unscored_and_shut(self) -> None:
        submission = self.submit("learner", "2", "text")
        self.question.correct_answer = ""
        self.question.save()

        with self.assertRaisesMessage(RuntimeError, "Due homework could not be scored"):
            DeadlineBackend().transition(DeadlineStage.HOMEWORK, self.homework.pk, NOW)

        homework = fetch_fresh(self.homework)
        self.assertEqual(homework.state, HomeworkState.OPEN.value)
        self.assertFalse(homework_accepting_submissions(homework))
        self.assertEqual(fetch_fresh(submission).total_score, 0)
