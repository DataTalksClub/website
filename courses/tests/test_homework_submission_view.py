from datetime import datetime
from unittest import mock

from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from courses.models import Submission
from courses.tests.homework_view_base import (
    HomeworkDetailViewTestBase,
    credentials,
)
from courses.views.homework_post_preview import handle_homework_post
from courses.views.homework_submission import HomeworkPostData

from .util import join_possible_answers


class HomeworkSubmissionViewTests(HomeworkDetailViewTestBase):
    def test_homework_detail_submission_post_no_submissions(self):
        self.assert_no_enrollment_or_submission()

        post_data = self.answer_post_data()
        response = self.post_homework(post_data)

        self.assert_redirects_to_homework(response)
        self.assert_enrollment_and_submission_exist()
        submission = self.get_saved_submission()
        self.assert_submission_answers(
            submission,
            {
                self.question1: "1",
                self.question2: "Some text",
                self.question3: "1,2",
                self.question4: "1",
                self.question5: "3.141516",
                self.question6: "1,2,3",
            },
        )

    @mock.patch("django.utils.timezone.now")
    def test_homework_detail_submission_post_with_submissions(
        self, mock_now
    ):
        naive_update_time = datetime(2020, 1, 1)
        update_time_now = timezone.make_aware(naive_update_time)
        mock_now.return_value = update_time_now
        self.create_submission_with_answers(question3_answer="1,2,3")

        post_data = self.updated_answer_post_data()
        response = self.post_homework(post_data)

        self.assert_redirects_to_homework(response)
        submission = Submission.objects.get(id=self.submission.id)
        self.assertEqual(submission.submitted_at, update_time_now)
        self.assert_submission_answers(
            submission,
            {
                self.question1: "1",
                self.question2: "Some other text",
                self.question3: "1,2,4",
                self.question4: "3",
                self.question5: "3.141516",
                self.question6: "1,2",
            },
        )

    def test_submit_homework_submission_artifacts(self):
        post_data = self.artifact_post_data()
        self.post_homework(post_data)

        submission = self.get_saved_submission()
        self.assert_submission_answers(
            submission,
            {
                self.question1: "1",
                self.question2: "Some text",
                self.question3: "1,2",
                self.question4: "1",
                self.question5: "3.141516",
                self.question6: "1,2,3",
            },
        )

    def test_post_with_lagging_standby_read_updates_the_primary_submission(self):
        """The submit re-reads the submission on the primary inside its transaction.

        Pre-write reads may ride the standby (``DB_REPLICA_UNTIL_WRITE``): a
        read that missed the learner's existing submission must never create a
        second one.
        """

        self.create_submission_with_answers(question3_answer="1,2")
        request = RequestFactory().post(self.homework_url(), self.answer_post_data())
        request.user = self.user
        # The view's success redirect carries a message; a bare factory
        # request needs the cookie storage for it.
        from django.contrib.messages.storage.cookie import CookieStorage

        request._messages = CookieStorage(request)
        stale = HomeworkPostData(
            request=request,
            course=self.course,
            homework=self.homework,
            questions=self.questions,
            submission=None,
            enrollment=self.enrollment,
        )

        response = handle_homework_post(stale)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            Submission.objects.filter(homework=self.homework, student=self.user).count(), 1
        )

    def test_submit_homework_submission_artifacts_dispayed_correctly(
        self,
    ):
        post_data = self.artifact_post_data(question1_answer="3\r\n")
        self.post_homework(post_data)

        homework_url = self.homework_url()
        response = self.client.get(homework_url)

        self.assert_saved_question_answers(response.context["question_answers"])

    def test_submit_homework_submission_artifacts_in_possible_answers(
        self,
    ):
        self.question1.possible_answers = join_possible_answers(
            ["Paris\r", "London\r", "Berlin"]
        )
        self.question1.save()
        self.client.login(**credentials)
        post_data = {f"answer_{self.question1.id}": ["1\r\n"]}
        url = reverse(
            "cohort_homework",
            kwargs={
                "course_slug": self.course.slug,
                "cohort_identifier": self.course.identifier,
                "homework_slug": self.homework.slug,
            },
        )

        self.client.post(url, post_data)
        response = self.client.get(url)
        context = response.context
        question_answers = context["question_answers"]

        question1, answer1 = question_answers[0]
        self.assertEqual(question1, self.question1)
        expected_options1 = [
            {"value": "Paris", "is_selected": True, "index": 1},
            {"value": "London", "is_selected": False, "index": 2},
            {"value": "Berlin", "is_selected": False, "index": 3},
        ]
        self.assertEqual(answer1["options"], expected_options1)
