from datetime import timedelta

from django.conf import settings
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from courses.models.homework import Homework
from courses.tests.homework_submission_validation_base import (
    HomeworkSubmissionValidationBase,
)


class HomeworkSubmissionClosedTests(HomeworkSubmissionValidationBase):
    def assert_closed_homework_response(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            "This homework is not open for submissions.",
        )
        # The redundant deadline/timezone/status facts are no longer rendered;
        # the closed state remains in the callout above the form.
        self.assertNotContains(response, '<dt class="mono-label">status</dt>')
        self.assertNotContains(response, "Not submitted")
        self.assertNotContains(response, 'name="answer_')
        self.assertNotContains(response, "Submission details")
        self.assertNotContains(response, "Save submission")

    def test_closed_homework_without_submission_hides_form(self):
        self.close_homework()
        self.client.login(
            username="test@test.com",
            password="12345",
        )

        homework_url = self.homework_url()
        response = self.client.get(homework_url)

        self.assert_closed_homework_response(response)

    def test_closed_homework_post_does_not_create_submission(self):
        self.close_homework()
        post_data = {
            f"answer_{self.question1.id}": ["1"],
            f"answer_{self.question2.id}": ["Some text"],
        }

        response = self.post_homework(post_data, follow=True)

        homework_url = self.homework_url()
        self.assertRedirects(response, homework_url)
        self.assertContains(response, "This homework is not open for submissions.")
        self.assert_no_submission()

    def test_submit_checks_primary_when_the_cached_deadline_changed(self):
        now = timezone.now()
        self.enterContext(
            self.settings(
                COMMUNITY_BASE={
                    **settings.COMMUNITY_BASE,
                    "COURSEWORK_DEADLINE_START_AT": (now - timedelta(days=10)).isoformat(),
                }
            )
        )
        self.client.force_login(self.user)
        self.client.get(self.homework_url())
        Homework.objects.filter(pk=self.homework.pk).update(
            due_date=now - timedelta(days=2),
        )

        with CaptureQueriesContext(connection) as captured:
            response = self.client.post(
                self.homework_url(), {f"answer_{self.question1.pk}": "1"}, follow=True
            )

        homework_checks = [
            query
            for query in captured
            if query["sql"].startswith('UPDATE "courses_homework"')
            or 'FROM "courses_homework"' in query["sql"]
        ]
        self.assertGreaterEqual(len(homework_checks), 1)
        self.assertRedirects(response, self.homework_url())
        self.assertContains(response, "This homework is not open for submissions.")
        self.assert_no_submission()
