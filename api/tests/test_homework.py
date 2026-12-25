"""
Tests for homework-related data API views.

Tests for homework_data_view.
The old HomeworkContentAPITestCase has been
replaced by tests in api/tests/ for the new /api/ endpoints.
"""

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from api.tests.staff_credentials import issue_staff_bearer
from courses.models import (
    Answer,
    Cohort,
    CourseRegistration,
    Enrollment,
    Homework,
    HomeworkState,
    Question,
    QuestionTypes,
    RegistrationCampaign,
    Submission,
)
from courses.tests.util import join_possible_answers
from management_auth.models import APICredential


class HomeworkDataAPITestCase(TestCase):
    """Tests for homework_data_view endpoint."""

    def setUp(self):
        self.user = User.objects.create(
            username="testuser",
            email="testuser@example.com",
            password="password",
        )
        # The caller is an operator, not the learner below: these exports and
        # the certificate update are staff-token endpoints.
        self.api_operator = User.objects.create(
            username="api-operator",
            email="api-operator@example.com",
            password="password",
            is_staff=True,
        )
        self.course = Cohort.objects.create(title="Test Course", slug="test-course")
        self.enrollment = Enrollment.objects.create(
            student=self.user,
            course=self.course,
        )
        self.client = Client()
        self.client.defaults["HTTP_AUTHORIZATION"] = issue_staff_bearer(self.api_operator)

    def create_homework(self):
        due_date = timezone.now() + timezone.timedelta(days=7)
        return Homework.objects.create(
            course=self.course,
            title="Test Homework",
            description="Test Homework Description",
            due_date=due_date,
            state=HomeworkState.OPEN.value,
            slug="test-homework",
        )

    def create_submission(self, homework):
        return Submission.objects.create(
            homework=homework,
            student=self.user,
            enrollment=self.enrollment,
            homework_link="https://github.com/DataTalksClub",
            faq_contribution_url="https://github.com/DataTalksClub/faq/pull/266",
        )

    def create_question(self, homework):
        possible_answer_options = ["Paris", "London", "Berlin"]
        possible_answers = join_possible_answers(possible_answer_options)
        return Question.objects.create(
            homework=homework,
            text="What is the capital of France?",
            question_type=QuestionTypes.MULTIPLE_CHOICE.value,
            possible_answers=possible_answers,
            correct_answer="1",
        )

    def homework_export_url(self, homework):
        return reverse(
            "api_homework_submissions_export",
            kwargs={
                "course_slug": self.course.slug,
                "homework_slug": homework.slug,
            },
        )

    def test_homework_consent_split_is_distinct_and_campaign_scoped(self):
        homework = self.create_homework()
        self.create_submission(homework)
        self.create_submission(homework)
        campaign = RegistrationCampaign.objects.create(
            slug="report-campaign", current_course=self.course
        )
        other_campaign = RegistrationCampaign.objects.create(
            slug="different-campaign", current_course=self.course
        )

        students = {}
        for label in ("unlinked", "declined", "other-campaign", "missing", "different-cohort"):
            student = User.objects.create(username=label, email=f"{label}@example.test")
            students[label] = student
            enrollment = Enrollment.objects.create(student=student, course=self.course)
            Submission.objects.create(homework=homework, student=student, enrollment=enrollment)
        for label, kwargs in (
            ("unlinked", {"user": None, "email_confirmed": True}),
            ("declined", {"accepted_nebius_sharing": False}),
            ("other-campaign", {"campaign": other_campaign}),
            ("different-cohort", {"course": Cohort.objects.create(slug="another-cohort")}),
        ):
            student = students[label]
            fields = {
                "user": student,
                "campaign": campaign,
                "email": student.email,
                "accepted_nebius_sharing": True,
            }
            CourseRegistration.objects.create(**(fields | kwargs))
        CourseRegistration.objects.create(
            user=self.user,
            campaign=campaign,
            email="former@example.test",
            accepted_nebius_sharing=True,
        )

        url = self.homework_export_url(homework)
        params = {"view": "consent-split", "campaign": campaign.slug}
        response = self.client.get(url, params)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(
            response.json(),
            {
                "consented": {"count": 2, "student_ids": [self.user.pk, students["unlinked"].pk]},
                "not_consented": {
                    "count": 4,
                    "student_ids": [
                        students[label].pk
                        for label in ("declined", "other-campaign", "missing", "different-cohort")
                    ],
                },
            },
        )
        self.assertEqual(
            self.client.get(url, params | {"counts_only": "true"}).json(),
            {
                "consented": {"count": 2},
                "not_consented": {"count": 4},
            },
        )
        self.assertGreaterEqual(Client().get(url, params).status_code, 400)

    def expected_course_data(self):
        return {
            "id": self.course.id,
            "slug": self.course.slug,
            "title": self.course.title,
            "description": self.course.description,
            "social_media_hashtag": self.course.social_media_hashtag,
        }

    def expected_homework_data(self, homework):
        return {
            "id": homework.id,
            "slug": homework.slug,
            "course": self.course.id,
            "title": homework.title,
            "description": homework.description,
            "learning_in_public_cap": homework.learning_in_public_cap,
            "homework_url_field": homework.homework_url_field,
            "time_spent_lectures_field": (homework.time_spent_lectures_field),
            "time_spent_homework_field": (homework.time_spent_homework_field),
            "faq_contribution_field": homework.faq_contribution_field,
            "state": homework.state,
        }

    def expected_submission_data(self, submission):
        return {
            "student_id": self.user.id,
            "homework_link": submission.homework_link,
            "learning_in_public_links": (submission.learning_in_public_links),
            "time_spent_lectures": submission.time_spent_lectures,
            "time_spent_homework": submission.time_spent_homework,
            "problems_comments": submission.problems_comments,
            "faq_contribution_url": submission.faq_contribution_url,
            "questions_score": submission.questions_score,
            "faq_score": submission.faq_score,
            "learning_in_public_score": (submission.learning_in_public_score),
            "total_score": submission.total_score,
        }

    def expected_answer_data(self, question, answer):
        return {
            "question_id": question.id,
            "answer_text": answer.answer_text,
            "is_correct": True,
        }

    def assert_fields(self, actual, expected):
        for field, expected_value in expected.items():
            self.assertEqual(actual[field], expected_value)

    def assert_course_data(self, actual_result):
        expected_course = self.expected_course_data()
        self.assert_fields(actual_result["course"], expected_course)

    def assert_homework_data(self, actual_result, homework):
        expected_homework = self.expected_homework_data(homework)
        self.assert_fields(actual_result["homework"], expected_homework)

    def assert_submission_data(self, actual_result, submission):
        submission_count = len(actual_result["submissions"])
        self.assertEqual(submission_count, 1)
        actual_submission = actual_result["submissions"][0]
        expected_submission = self.expected_submission_data(submission)
        self.assert_fields(actual_submission, expected_submission)
        return actual_submission

    def assert_answer_data(self, actual_submission, question, answer):
        answer_count = len(actual_submission["answers"])
        self.assertEqual(answer_count, 1)
        expected_answer = self.expected_answer_data(question, answer)
        self.assert_fields(
            actual_submission["answers"][0],
            expected_answer,
        )

    def test_homework_data_view(self):
        homework = self.create_homework()
        submission = self.create_submission(homework)
        question = self.create_question(homework)
        answer = Answer.objects.create(
            submission=submission,
            question=question,
            answer_text="1",
            is_correct=True,
        )

        export_url = self.homework_export_url(homework)
        response = self.client.get(export_url)

        self.assertEqual(response.status_code, 200)
        actual_result = response.json()
        self.assert_course_data(actual_result)
        self.assert_homework_data(actual_result, homework)
        actual_submission = self.assert_submission_data(
            actual_result,
            submission,
        )
        self.assert_answer_data(actual_submission, question, answer)

    def test_summary_exports_only_submission_times_and_scores(self):
        homework = self.create_homework()
        later = self.create_submission(homework)
        later.submitted_at = later.submitted_at.replace(microsecond=123000)
        later.save(update_fields=["submitted_at"])
        earlier = self.create_submission(homework)
        earlier.submitted_at = later.submitted_at - timezone.timedelta(days=1)
        earlier.questions_score = earlier.total_score = 5
        earlier.save()
        url = self.homework_export_url(homework)

        response = self.client.get(url, {"view": "summary"})

        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(
            response.json(),
            {
                "homework_state": homework.state,
                "submissions": [
                    {
                        "student_id": submission.student_id,
                        "submitted_at": submission.submitted_at.isoformat(
                            timespec="milliseconds"
                        ).replace("+00:00", "Z"),
                        "questions_score": submission.questions_score,
                        "faq_score": submission.faq_score,
                        "learning_in_public_score": submission.learning_in_public_score,
                        "total_score": submission.total_score,
                    }
                    for submission in (earlier, later)
                ],
            },
        )

    def test_summary_requires_course_operations_scope(self):
        homework = self.create_homework()
        APICredential.objects.all().update(scopes=[])

        response = self.client.get(self.homework_export_url(homework), {"view": "summary"})

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "staff_token_required")
