import json

from courses.models import (
    Enrollment,
    PeerReview,
    PeerReviewState,
    ProjectEvaluationScore,
    ProjectState,
    ProjectSubmission,
    ReviewCriteria,
    User,
)
from courses.project_assignment import ProjectActionStatus
from courses.project_review_scores import calculate_median_score
from courses.project_scoring import score_project
from courses.services.cmp_content_import import _coerce
from courses.tests.project_score_base import ProjectEvaluationTestBase

non_submitter_credentials = dict(
    username="bystander@test.com",
    email="bystander@test.com",
    password="12345",
)


class ProjectResultsTestCase(ProjectEvaluationTestBase):
    def test_project_results_shows_review_option_vote_counts(self):
        checkbox_criteria = self.create_checkbox_criteria()
        self.submit_checkbox_responses(checkbox_criteria)

        status, _ = score_project(self.project)
        self.assertEqual(status, ProjectActionStatus.OK)

        response = self.project_results_response()

        self.assertEqual(response.status_code, 200)
        self.assert_option_vote_counts(response)
        self.assert_option_vote_content(response)

    def test_options_stored_as_json_string_still_render(self):
        # Production rows imported from CMP hold the option list as a jsonb
        # string (intake 22a67c49); the results page raised AttributeError.
        checkbox_criteria = self.create_checkbox_criteria()
        self.submit_checkbox_responses(checkbox_criteria)
        status, _ = score_project(self.project)
        self.assertEqual(status, ProjectActionStatus.OK)
        ReviewCriteria.objects.filter(pk=checkbox_criteria.pk).update(
            options=json.dumps(checkbox_criteria.options)
        )
        stored = ReviewCriteria.objects.values_list("options", flat=True).get(
            pk=checkbox_criteria.pk
        )
        self.assertIsInstance(stored, str)

        response = self.project_results_response()

        self.assertEqual(response.status_code, 200)
        self.assert_option_vote_counts(response)
        self.assertContains(response, "Feature engineering")

    def test_cmp_import_decodes_text_options(self):
        options = [{"criteria": "Poor", "score": 0}]
        self.assertEqual(_coerce("options", json.dumps(options)), options)
        self.assertEqual(_coerce("options", options), options)


class NoSubmissionResultsTests(ProjectEvaluationTestBase):
    """An authenticated reader without a submitted project gets the empty
    state, not a crash, and the GET creates nothing (audit BE-17)."""

    def setUp(self):
        super().setUp()
        self.bystander = User.objects.create_user(**non_submitter_credentials)
        Enrollment.objects.create(student=self.bystander, course=self.course)

    def results_response_for_bystander(self):
        from django.test import Client
        from django.urls import reverse

        client = Client()
        client.login(**non_submitter_credentials)
        results_url = reverse(
            "cohort_project_results",
            args=[self.course.course.slug, self.course.identifier, self.project.slug],
        )
        return client.get(results_url)

    def test_authenticated_non_submitter_sees_the_empty_state(self):
        submissions_before = ProjectSubmission.objects.count()

        response = self.results_response_for_bystander()

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, "You did not make a submission for this project."
        )
        self.assertEqual(response.context["submission"], None)
        self.assertEqual(response.context["scores"], [])
        self.assertEqual(response.context["feedback"], [])
        self.assertTrue(response.context["is_authenticated"])
        self.assertEqual(ProjectSubmission.objects.count(), submissions_before)

    def test_volunteer_only_submitter_still_gets_the_empty_state(self):
        # A volunteer reviewer technically has a submission row, but it is
        # excluded from graded results by volunteer_review_only.
        ProjectSubmission.objects.create(
            project=self.project,
            student=self.bystander,
            enrollment=self.bystander.enrollment_set.get(),
            github_link="https://github.com/volunteer/project",
            commit_id="volunt01",
            volunteer_review_only=True,
        )

        response = self.results_response_for_bystander()

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, "You did not make a submission for this project."
        )

    def test_anonymous_reader_still_sees_the_sign_in_message(self):
        from django.test import Client
        from django.urls import reverse

        response = Client().get(
            reverse(
                "cohort_project_results",
                args=[
                    self.course.course.slug,
                    self.course.identifier,
                    self.project.slug,
                ],
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "log in")


class NoReviewFallbackResultsTests(ProjectEvaluationTestBase):
    """Median fallback scores exist without any submitted review responses;
    rendering them must not crash and must show zero votes per option."""

    def save_median_fallback_scores(self, criteria):
        _total, scores = calculate_median_score(self.submission, [criteria])
        for score in scores:
            score.save()
        return scores

    def test_median_scores_without_responses_render_zero_votes(self):
        scores = self.save_median_fallback_scores(self.criteria)
        # Scores are shown once the project is completed, the state scoring
        # leaves it in.
        self.project.state = ProjectState.COMPLETED.value
        self.project.save(update_fields=["state"])

        response = self.project_results_response()

        self.assertEqual(response.status_code, 200)
        rendered = response.context["scores"]
        self.assertEqual(len(rendered), 1)
        self.assertEqual(rendered[0].pk, scores[0].pk)
        for option in rendered[0].option_vote_counts:
            self.assertEqual(option["votes"], 0)

    def test_one_criterion_without_responses_among_populated_ones(self):
        # The peer reviews answer only the first criterion; the second one
        # still carries an evaluation score (median fallback) but no votes.
        answered = self.create_checkbox_criteria()
        self.submit_checkbox_responses(answered)
        status, message = score_project(self.project)
        self.assertEqual(status, ProjectActionStatus.OK, message)
        unanswered = self.create_review_criteria()
        self.save_median_fallback_scores(unanswered)

        response = self.project_results_response()

        self.assertEqual(response.status_code, 200)
        votes_by_description = {
            option["criteria"]: option["votes"]
            for score in response.context["scores"]
            for option in score.option_vote_counts
        }
        self.assertEqual(
            votes_by_description,
            {
                "Data cleaning": 1,
                "Feature engineering": 1,
                "Model evaluation": 3,
                "Poor": 0,
                "Satisfactory": 0,
                "Good": 0,
                "Excellent": 0,
            },
        )
        # Zero votes on the unanswered criterion do not change its awarded
        # median score.
        self.assertTrue(
            ProjectEvaluationScore.objects.filter(
                submission=self.submission,
                review_criteria=unanswered,
            ).exists()
        )


class ResultsBeforeCompletionTests(ProjectEvaluationTestBase):
    """Results are final only once the project is completed (scored).

    Before that the submission's score fields are still their defaults, so the
    page must not read them out as "Failed / 0 / reviewed enough peers: No"
    (audit 2026-12-17, bug 2).  It says the results are not ready, what is
    pending and where to go, and keeps the outcome, the breakdown and the peer
    feedback out.
    """

    def set_state(self, state):
        self.project.state = state.value
        self.project.save(update_fields=["state"])

    def assert_not_ready(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["results_ready"])
        self.assertContains(response, "Results are not ready yet")
        self.assertContains(response, 'class="callout callout-info results-pending"')
        self.assertNotContains(response, "Failed")
        self.assertNotContains(response, "Passed")
        self.assertNotContains(response, 'id="project-outcome-heading"')
        self.assertNotContains(response, "reviewed enough peers")
        self.assertNotContains(response, 'id="criteria-breakdown-heading"')
        self.assertNotContains(response, 'id="score-components-heading"')
        self.assertNotContains(response, 'id="peer-feedback-heading"')
        # What was submitted is still shown.
        self.assertContains(response, "https://github.com/user/project")

    def project_url(self):
        from django.urls import reverse

        return reverse(
            "cohort_project",
            args=[self.course.course.slug, self.course.identifier, self.project.slug],
        )

    def eval_url(self):
        from django.urls import reverse

        return reverse(
            "cohort_projects_eval",
            args=[self.course.course.slug, self.course.identifier, self.project.slug],
        )

    def test_peer_review_state_names_review_progress_and_links_to_reviews(self):
        # The base's three reviews are of this learner's project; one peer
        # has already submitted, with a note.
        incoming = self.peer_reviews[0]
        incoming.state = PeerReviewState.SUBMITTED.value
        incoming.note_to_peer = "Peer note that is not final yet"
        incoming.save()
        # The learner's own three assigned reviews, one submitted.
        for index, peer_review in enumerate(self.peer_reviews):
            PeerReview.objects.create(
                reviewer=self.submission,
                submission_under_evaluation=peer_review.reviewer,
                state=(
                    PeerReviewState.SUBMITTED.value
                    if index == 0
                    else PeerReviewState.TO_REVIEW.value
                ),
                optional=False,
            )

        response = self.project_results_response()

        self.assert_not_ready(response)
        self.assertContains(response, "Peer review is in progress")
        self.assertContains(response, "You have submitted 1 of 3 assigned peer reviews.")
        self.assertContains(response, f'href="{self.eval_url()}"')
        self.assertContains(response, "Go to peer reviews")
        self.assertContains(response, f'href="{self.project_url()}"')
        # Reviewers can still change their reviews: no feedback before the end.
        self.assertNotContains(response, "Peer note that is not final yet")
        self.assertEqual(response.context["feedback"], [])

    def test_collecting_submissions_state_points_back_to_the_project(self):
        self.set_state(ProjectState.COLLECTING_SUBMISSIONS)

        response = self.project_results_response()

        self.assert_not_ready(response)
        self.assertContains(response, "still open for submissions")
        self.assertContains(response, "Back to the project")
        self.assertContains(response, f'href="{self.project_url()}"')
        self.assertNotContains(response, "Go to peer reviews")

    def test_closed_state_is_not_ready_either(self):
        self.set_state(ProjectState.CLOSED)

        response = self.project_results_response()

        self.assert_not_ready(response)
        self.assertContains(response, "This project has not been scored.")
        self.assertContains(response, "Back to the project")

    def test_completed_and_failed_shows_the_failed_outcome(self):
        self.set_state(ProjectState.COMPLETED)

        response = self.project_results_response()

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["results_ready"])
        self.assertNotContains(response, "Results are not ready yet")
        self.assertContains(response, '<span class="status-pill status-pill-wait">Failed</span>')
        self.assertContains(response, "reviewed enough peers")

    def test_completed_and_passed_shows_the_passed_outcome(self):
        self.set_state(ProjectState.COMPLETED)
        ProjectSubmission.objects.filter(pk=self.submission.pk).update(
            passed=True, total_score=0, project_score=0
        )

        response = self.project_results_response()

        self.assertContains(response, '<span class="status-pill status-pill-live">Passed</span>')
        self.assertNotContains(response, "Results are not ready yet")

    def test_score_components_spell_out_learning_in_public(self):
        self.set_state(ProjectState.COMPLETED)

        response = self.project_results_response()

        self.assertContains(response, "<dt>Project learning in public</dt>")
        self.assertContains(response, "<dt>Peer review learning in public</dt>")
        self.assertNotContains(response, "LiP")

    def test_submitted_at_uses_the_site_datetime_format(self):
        from datetime import UTC, datetime

        ProjectSubmission.objects.filter(pk=self.submission.pk).update(
            submitted_at=datetime(2026, 8, 29, 10, 0, tzinfo=UTC)
        )
        for state in (ProjectState.PEER_REVIEWING, ProjectState.COMPLETED):
            with self.subTest(state=state):
                self.set_state(state)

                response = self.project_results_response()

                self.assertContains(
                    response,
                    '<time datetime="2026-08-29T10:00:00+00:00">'
                    "29 August 2026 (Sat), 10:00</time>",
                    html=True,
                )
                # Django's default rendering of a datetime, the old output.
                self.assertNotContains(response, "Aug. 29, 2026")
