"""Tests for batched Answer upserts in save_homework_answers."""

from datetime import datetime, timedelta
from unittest import mock

from django.db import IntegrityError, connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from courses.models import Answer, Submission
from courses.scoring import score_homework_submissions
from courses.tests.homework_view_base import HomeworkDetailViewTestBase
from courses.views.homework_submission import save_homework_answers


class HomeworkAnswerBatchingTests(HomeworkDetailViewTestBase):
    def setUp(self):
        super().setUp()
        self.questions = [
            self.question1,
            self.question2,
            self.question3,
            self.question4,
            self.question5,
            self.question6,
        ]

    def test_save_homework_answers_uses_constant_query_count(self):
        from courses.services.enrollment import enroll_learner

        enrollment, _ = enroll_learner(self.user, self.course)
        submission = Submission.objects.create(
            homework=self.homework,
            student=self.user,
            enrollment=enrollment,
        )
        answers_dict = {
            f"answer_{self.question1.id}": "1",
            f"answer_{self.question2.id}": "Updated text",
            f"answer_{self.question3.id}": "1,2",
            f"answer_{self.question4.id}": "2",
            f"answer_{self.question5.id}": "3.141516",
            f"answer_{self.question6.id}": "1,2,3",
        }

        with CaptureQueriesContext(connection) as new_ctx:
            save_homework_answers(submission, self.questions, answers_dict)
        self.assertEqual(len(new_ctx), 1)

        with CaptureQueriesContext(connection) as update_ctx:
            save_homework_answers(submission, self.questions, answers_dict)
        self.assertEqual(len(update_ctx), 1)

    def test_new_partial_and_resubmitted_answers_preserve_values_timestamps_and_scores(self):
        before_create = timezone.now()
        partial_post = {
            f"answer_{self.question1.id}": ["1"],
            f"answer_{self.question2.id}": ["Some text"],
            f"answer_{self.question3.id}": ["1", "2"],
        }
        with CaptureQueriesContext(connection) as captured:
            response = self.post_homework(partial_post)
        submission_queries = [
            query["sql"] for query in captured if '"courses_submission"' in query["sql"]
        ]
        self.assertEqual(sum(sql.startswith("SELECT") for sql in submission_queries), 1)
        self.assertEqual(sum(sql.startswith("INSERT") for sql in submission_queries), 1)
        self.assertFalse(any(sql.startswith("UPDATE") for sql in submission_queries))
        after_create = timezone.now()

        self.assert_redirects_to_homework(response)

        submission = Submission.objects.get(homework=self.homework, student=self.user)
        self.assertGreaterEqual(submission.submitted_at, before_create)
        self.assertLessEqual(submission.submitted_at, after_create)
        self.assert_submission_answers(
            submission,
            {
                self.question1: "1",
                self.question2: "Some text",
                self.question3: "1,2",
                self.question4: None,
                self.question5: None,
                self.question6: None,
            },
        )

        t2 = timezone.make_aware(datetime(2026, 12, 2, 12, 30, 0))
        with mock.patch("django.utils.timezone.now", return_value=t2):
            resubmit_post = {
                f"answer_{self.question1.id}": ["2"],
                f"answer_{self.question2.id}": ["Updated text"],
                f"answer_{self.question4.id}": ["3"],
                f"answer_{self.question5.id}": ["3.141516"],
                f"answer_{self.question6.id}": ["1", "2"],
            }
            response = self.post_homework(resubmit_post)

        self.assert_redirects_to_homework(response)
        submission.refresh_from_db()
        self.assertEqual(submission.submitted_at, t2)
        self.assertEqual(Answer.objects.filter(submission=submission).count(), 6)
        self.assert_submission_answers(
            submission,
            {
                self.question1: "2",
                self.question2: "Updated text",
                self.question3: None,
                self.question4: "3",
                self.question5: "3.141516",
                self.question6: "1,2",
            },
        )

        self.homework.due_date = timezone.now() - timedelta(hours=1)
        self.homework.save(update_fields=["due_date"])
        score_homework_submissions(self.homework.id)

        submission.refresh_from_db()
        self.assertGreater(submission.questions_score, 0)
        self.assertEqual(
            submission.total_score,
            submission.questions_score + submission.faq_score + submission.learning_in_public_score,
        )

    def test_answer_unique_constraint_rejects_duplicate_submission_question(self):
        submission = self.create_submission_with_answers()
        with self.assertRaises(IntegrityError):
            Answer.objects.create(
                submission=submission,
                question=self.question1,
                answer_text="2",
            )
