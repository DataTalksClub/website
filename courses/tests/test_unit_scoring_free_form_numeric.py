from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from courses.homework_answer_checks import is_answer_correct
from courses.models import Answer, Cohort, Homework, Question, Submission
from courses.views.homework_answers import process_scored_free_form_answer
from courses.views.homework_steps import question_result


class RetiredHomeworkAnswerTypesTests(TestCase):
    def test_numeric_answer_types_cannot_be_created(self):
        cohort = Cohort.objects.create(slug="answer-types", title="Answer types")
        homework = Homework.objects.create(
            course=cohort, slug="test", title="Test", due_date=timezone.now()
        )
        for answer_type in ("FLT", "INT"):
            with self.subTest(answer_type=answer_type), self.assertRaises(IntegrityError):
                with transaction.atomic():
                    Question.objects.create(
                        homework=homework,
                        text="Number",
                        question_type="FF",
                        answer_type=answer_type,
                    )

    def test_choice_surveys_with_any_and_no_key_still_grant_credit(self):
        for question_type in ("MC", "CB"):
            with self.subTest(question_type=question_type):
                survey = Question(
                    question_type=question_type, answer_type="ANY", possible_answers="A\nB"
                )
                self.assertTrue(is_answer_correct(survey, Answer(answer_text="2")))


class RetireNumericQuestionTypesMigrationTests(TransactionTestCase):
    previous = ("courses", "0094_cohort_certificate_fields")

    def test_migration_converts_numeric_questions_and_keeps_stored_answers_and_scores(self):
        self.addCleanup(self._migrate_latest)
        student = get_user_model().objects.create_user(username="migration-student")
        executor = MigrationExecutor(connection)
        executor.migrate([self.previous])
        old_apps = executor.loader.project_state([self.previous]).apps
        old_questions = old_apps.get_model("courses", "Question")
        course = old_apps.get_model("courses", "Course").objects.create(
            slug="prior-scores", title="Prior scores"
        )
        cohort = old_apps.get_model("courses", "Cohort").objects.create(
            course=course, slug="prior-scores", title="Prior scores"
        )
        homework = old_apps.get_model("courses", "Homework").objects.create(
            course=cohort, slug="test", title="Test", due_date=timezone.now(), state="SC"
        )
        floats = old_questions.objects.create(
            homework_id=homework.pk,
            text="Accuracy",
            question_type="FF",
            answer_type="FLT",
            correct_answer="0.81",
        )
        integers = old_questions.objects.create(
            homework_id=homework.pk,
            text="Count",
            question_type="FL",
            answer_type="INT",
            correct_answer="42",
        )
        choice = old_questions.objects.create(
            homework_id=homework.pk,
            text="Select a value",
            question_type="MC",
            answer_type="INT",
            correct_answer="2",
            possible_answers="20\n42",
        )
        enrollment = old_apps.get_model("courses", "Enrollment").objects.create(
            student_id=student.pk, course=cohort
        )
        old_submission = old_apps.get_model("courses", "Submission").objects.create(
            student_id=student.pk,
            homework=homework,
            enrollment=enrollment,
            questions_score=1,
            total_score=4,
        )
        old_graded = old_apps.get_model("courses", "Answer").objects.create(
            submission=old_submission, question_id=floats.pk, answer_text="0.75", is_correct=False
        )
        self._migrate_latest()

        submission = Submission.objects.get(pk=old_submission.pk)
        graded = Answer.objects.get(pk=old_graded.pk)
        self.assertEqual((submission.questions_score, submission.total_score), (1, 4))
        self.assertEqual((graded.answer_text, graded.is_correct), ("0.75", False))
        self.assertFalse(question_result(graded.question, graded).correct)
        self.assertEqual(
            process_scored_free_form_answer(graded.question, graded)["correctly_selected_class"],
            "option-answer-incorrect",
        )

        for pk, expected in ((floats.pk, "0.81"), (integers.pk, "42")):
            with self.subTest(question=pk):
                converted = Question.objects.get(pk=pk)
                self.assertEqual(
                    (converted.answer_type, converted.correct_answer), ("ANY", expected)
                )
                self.assertTrue(is_answer_correct(converted, Answer(answer_text="Notebook result")))
                for blank in (None, "", "   "):
                    self.assertFalse(is_answer_correct(converted, Answer(answer_text=blank)))

        converted = Question.objects.get(pk=choice.pk)
        self.assertEqual((converted.answer_type, converted.correct_answer), ("ANY", "2"))
        self.assertTrue(is_answer_correct(converted, Answer(answer_text="2")))
        self.assertFalse(is_answer_correct(converted, Answer(answer_text="1")))

    def _migrate_latest(self):
        # Every later migration was unapplied too; the next test needs them all.
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
