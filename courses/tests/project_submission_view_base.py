from dataclasses import dataclass
from typing import Any

from community_base.mail.models import EmailDelivery
from community_base.mail.service import IDEMPOTENCY_PATTERN

from courses.tests.project_view_base import ProjectViewTestBase
from courses.views.project_confirmation import (
    project_confirmation_idempotency_key,
)


@dataclass(frozen=True)
class InvalidProjectSubmissionExpectation:
    response: Any
    db_submission: Any
    data: dict[str, Any]
    learning_in_public_links: list[str]


class ProjectSubmissionViewTestBase(ProjectViewTestBase):
    def assert_project_confirmation_email(self, response):
        self.assertEqual(response.status_code, 302)
        submission = self.get_project_submission()
        delivery = EmailDelivery.objects.get(purpose="project-submission-confirmation")
        self.assertEqual(delivery.recipient_email, "test@test.com")
        self.assertEqual(delivery.category, "submission-results")
        self.assertEqual(
            delivery.idempotency_key,
            project_confirmation_idempotency_key(submission),
        )
        # The key reaches community_base.mail.send, which refuses anything
        # the pattern below does not match; an aware isoformat's "+" is
        # exactly that.
        self.assertRegex(delivery.idempotency_key, IDEMPOTENCY_PATTERN)
        context = delivery.context_data

        self.assert_project_confirmation_context(context, submission)
        self.assert_project_submission_fields(context)
        self.assertIn(
            "GitHub repository: https://github.com/test/project",
            context["submission_summary_text"],
        )

    def prepare_project_with_learning_cap(self):
        self.project.learning_in_public_cap_project = 7
        self.project.save()

    def invalid_link_existing_submission(self):
        learning_in_public_links = [
            "https://example.com/post-1",
            "https://example.com/post-2",
        ]
        return self.create_existing_project_submission(
            github_link="https://github.com/alexeygrigorev/llm-rag-workshop",
            learning_in_public_links=learning_in_public_links,
        )

    def invalid_project_submission_links(self):
        links = []
        links.append("https://example.com/post-1")
        links.append("https://example.com/post-2")
        links.append("https://example.com/post-3")
        return links

    def invalid_project_submission_data(self, learning_in_public_links):
        link_fields = {"learning_in_public_links": learning_in_public_links}
        return self.project_submission_data(
            github_link="https://github.com/alexeygrigorev/404",
            commit_id="123456f",
            **link_fields,
        )

    def assert_invalid_project_submission_preserved(
        self,
        expectation,
    ):
        self.assertEqual(expectation.response.status_code, 200)
        form = expectation.response.context["project_form"]
        self.assertEqual(
            form["github_link"].value(),
            expectation.data["github_link"],
        )
        self.assertEqual(
            form["commit_id"].value(),
            expectation.data["commit_id"],
        )
        self.assertEqual(
            form.learning_in_public_values,
            expectation.learning_in_public_links,
        )
        self.assert_db_submission_unchanged(
            expectation.db_submission,
            expectation.data,
            expectation.learning_in_public_links,
        )
