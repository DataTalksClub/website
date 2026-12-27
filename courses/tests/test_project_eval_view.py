import re

from django.urls import reverse

from courses.models import (
    PeerReview,
    ProjectState,
    ProjectSubmission,
)
from courses.tests.project_eval_base import (
    ProjectEvaluationTestBase,
    credentials,
)


class ProjectEvaluationViewTestCase(ProjectEvaluationTestBase):
    def open_peer_review_without_submission(self):
        self.project.state = ProjectState.PEER_REVIEWING.value
        self.project.save()
        self.submission.delete()

    def create_volunteer_review(self):
        volunteer_submission = ProjectSubmission.objects.create(
            project=self.project,
            student=self.user,
            enrollment=self.enrollment,
            github_link="https://github.com/example/volunteer",
            commit_id="abcdef1",
            volunteer_review_only=True,
        )
        PeerReview.objects.create(
            submission_under_evaluation=self.other_submission,
            reviewer=volunteer_submission,
            note_to_peer="",
            optional=True,
        )

    def get_authenticated_eval_view(self):
        self.client.login(**credentials)
        eval_url = self.eval_view_url()
        return self.client.get(eval_url)

    def assert_optional_reviews_visible_without_submission(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["has_submission"])
        self.assertContains(response, "Selected reviews")
        self.assertContains(
            response,
            "these reviews are for practice and feedback",
        )
        self.assertContains(response, self.other_enrollment.display_name)
        self.assertNotContains(response, "Review progress")

    def test_assigned_reviewer_sees_invalid_repository_flag(self):
        # CMP db90301.
        self.other_submission.invalid_repository_flagged = True
        self.other_submission.save(update_fields=["invalid_repository_flagged"])

        response = self.get_eval_submit_response()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Repository link flagged")
        self.assertContains(response, "not a GitHub repository URL")

    def test_eval_view_authenticated_no_submission(self):
        self.project.state = ProjectState.PEER_REVIEWING.value
        self.project.save()
        self.submission.delete()

        self.client.login(**credentials)
        url = reverse(
            "cohort_projects_eval",
            args=[self.course.course.slug, self.course.identifier, self.project.slug],
        )

        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "projects/eval.html")
        self.assertFalse(response.context["has_submission"])
        self.assertContains(
            response,
            "you can still volunteer to evaluate submissions",
            status_code=200,
        )
        self.assertNotContains(
            response,
            "Review progress",
            status_code=200,
        )

    def test_eval_view_shows_optional_reviews_without_submission(self):
        self.open_peer_review_without_submission()
        self.create_volunteer_review()

        response = self.get_authenticated_eval_view()

        self.assert_optional_reviews_visible_without_submission(response)

    def test_eval_view_authenticated_with_submission(self):
        self.project.state = ProjectState.PEER_REVIEWING.value
        self.project.save()
        self.client.login(**credentials)
        url = reverse(
            "cohort_projects_eval",
            args=[self.course.course.slug, self.course.identifier, self.project.slug],
        )

        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "projects/eval.html")
        self.assertTrue(response.context["has_submission"])
        self.assertNotContains(
            response,
            "you did not submit your project",
            status_code=200,
        )
        self.assertContains(
            response,
            "Evaluate",
            status_code=200,
        )

    def test_eval_view_separates_assigned_and_selected_reviews(self):
        self.project.state = ProjectState.PEER_REVIEWING.value
        self.project.save()
        PeerReview.objects.create(
            submission_under_evaluation=self.other_submission,
            reviewer=self.submission,
            note_to_peer="",
            optional=True,
        )

        self.client.login(**credentials)
        eval_url = reverse(
            "cohort_projects_eval",
            args=[self.course.course.slug, self.course.identifier, self.project.slug],
        )
        response = self.client.get(eval_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Review progress")
        self.assertContains(response, "Selected reviews")
        assigned_reviews_count = len(response.context["assigned_reviews"])
        selected_reviews_count = len(response.context["selected_reviews"])
        self.assertEqual(assigned_reviews_count, 1)
        self.assertEqual(selected_reviews_count, 1)

    def test_eval_view_shows_closed_message_when_project_is_not_peer_reviewing(
        self,
    ):
        self.project.state = ProjectState.COMPLETED.value
        self.project.save()
        self.client.login(**credentials)
        url = reverse(
            "cohort_projects_eval",
            args=[self.course.course.slug, self.course.identifier, self.project.slug],
        )

        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "projects/eval.html")
        self.assertContains(
            response,
            "Peer review form is closed.",
            status_code=200,
        )
        self.assertNotContains(
            response,
            "Review progress",
            status_code=200,
        )

    def test_eval_view_shows_not_open_message_before_peer_review(self):
        # CMP 3256766.
        not_open_text = "Peer review opens after submissions close and reviewers are assigned."
        for state in (
            ProjectState.CLOSED.value,
            ProjectState.COLLECTING_SUBMISSIONS.value,
        ):
            for has_submission in (True, False):
                with self.subTest(state=state, has_submission=has_submission):
                    self.project.state = state
                    self.project.save()
                    if not has_submission:
                        ProjectSubmission.objects.filter(
                            project=self.project,
                            student=self.user,
                        ).delete()
                    response = self.get_authenticated_eval_view()

                    self.assertEqual(response.status_code, 200)
                    self.assertContains(response, not_open_text)
                    self.assertNotContains(response, "Peer review form is closed")
                    self.assertNotContains(response, "submission window is closed")
                    self.assertNotContains(response, "Review progress")

    def test_eval_view_anonymous_sees_not_open_message_before_peer_review(self):
        # CMP 89ea396: the message does not depend on the user.
        self.project.state = ProjectState.COLLECTING_SUBMISSIONS.value
        self.project.save()

        response = self.client.get(self.eval_view_url())

        self.assertContains(
            response, "Peer review opens after submissions close and reviewers are assigned."
        )
        self.assertNotContains(response, "This form will open after")
        self.assertNotContains(response, "Peer review form is closed")

    def test_eval_view_open_state_shows_neither_message(self):
        self.project.state = ProjectState.PEER_REVIEWING.value
        self.project.save()

        response = self.get_authenticated_eval_view()

        self.assertContains(response, "Review progress")
        self.assertNotContains(response, "Peer review form is closed")
        self.assertNotContains(
            response, "Peer review opens after submissions close and reviewers are assigned."
        )

    def test_eval_view_closed_state_does_not_show_not_open_message(self):
        self.project.state = ProjectState.COMPLETED.value
        self.project.save()

        response = self.get_authenticated_eval_view()

        self.assertContains(response, "Peer review form is closed.")
        self.assertNotContains(
            response, "Peer review opens after submissions close and reviewers are assigned."
        )

    def test_eval_view_shows_no_submission_closed_message_when_completed(self):
        self.project.state = ProjectState.COMPLETED.value
        self.project.save()
        self.submission.delete()
        self.client.login(**credentials)
        url = reverse(
            "cohort_projects_eval",
            args=[self.course.course.slug, self.course.identifier, self.project.slug],
        )

        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "projects/eval.html")
        self.assertContains(
            response,
            "submission window is closed",
            status_code=200,
        )
        self.assertNotContains(
            response,
            "Submission details",
            status_code=200,
        )

    def eval_submit_url_for(self, review):
        return reverse(
            "cohort_projects_eval_submit",
            args=[
                self.course.course.slug,
                self.course.identifier,
                self.project.slug,
                review.id,
            ],
        )

    def assert_review_link_is_the_route(self, response, review):
        # The whole attribute, not a substring: the route is slashless, and a
        # link ending in "/" still contains it -- as a 404 (intake d3ddf544).
        self.assertContains(response, f'href="{self.eval_submit_url_for(review)}">')
        self.assertNotContains(response, f'href="{self.eval_submit_url_for(review)}/"')

    def test_eval_review_links_match_reverse_without_reversing(self):
        # The per-review links are literal paths (no {% url %} per row);
        # they must keep matching the named route (speed intake).
        response = self.get_authenticated_eval_view()

        self.assertEqual(response.status_code, 200)
        self.assert_review_link_is_the_route(response, self.peer_review)

    def test_selected_review_links_match_reverse_without_reversing(self):
        selected = PeerReview.objects.create(
            submission_under_evaluation=self.other_submission,
            reviewer=self.submission,
            note_to_peer="",
            optional=True,
        )

        response = self.get_authenticated_eval_view()

        self.assertEqual(response.status_code, 200)
        self.assert_review_link_is_the_route(response, self.peer_review)
        self.assert_review_link_is_the_route(response, selected)

    def test_volunteer_review_link_matches_reverse_without_submission(self):
        self.open_peer_review_without_submission()
        self.create_volunteer_review()
        selected = PeerReview.objects.get(optional=True)

        response = self.get_authenticated_eval_view()

        self.assertEqual(response.status_code, 200)
        self.assert_review_link_is_the_route(response, selected)

    def test_every_rendered_review_link_opens_its_evaluation_form(self):
        # The learner's path: each "Evaluate" link on the list opens the form.
        PeerReview.objects.create(
            submission_under_evaluation=self.other_submission,
            reviewer=self.submission,
            note_to_peer="",
            optional=True,
        )
        response = self.get_authenticated_eval_view()

        links = re.findall(r'href="([^"]*/eval/\d+)"', response.content.decode())

        self.assertEqual(len(links), 2)
        for link in links:
            with self.subTest(link=link):
                page = self.client.get(link)
                self.assertEqual(page.status_code, 200)
                self.assertTemplateUsed(page, "projects/eval_submit.html")
