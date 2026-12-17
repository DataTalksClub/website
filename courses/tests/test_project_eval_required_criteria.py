"""A peer review cannot be submitted with a required criterion unanswered.

A single-choice criterion (radio buttons; a YAML "scale") needs one option.  A
checklist (checkboxes; the YAML bonus rows) is any subset, the empty one
included.  A rejected submit saves nothing, leaves the review "to review" and
shows the form again with an error summary and an error beside each
unanswered criterion (audit 2026-12-17, bug 1: the form used to accept an
empty review and count it as done).
"""

from datetime import timedelta

from community_base.coursework.project_criteria import parse_criteria
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from courses.models import (
    Cohort,
    Course,
    CriteriaResponse,
    Enrollment,
    PeerReview,
    PeerReviewState,
    Project,
    ProjectState,
    ProjectSubmission,
    User,
)
from courses.tests.project_eval_base import (
    ProjectEvaluationTestBase,
    fetch_fresh,
)

YAML_CRITERIA = parse_criteria(
    [
        {
            "id": "problem-description",
            "title": "Problem description",
            "description": "Is the problem clearly described?",
            "type": "scale",
            "options": [
                {"points": 0, "text": "Missing"},
                {"points": 2, "text": "Clear"},
            ],
        },
        {
            "id": "bonus-tests",
            "title": "Unit tests",
            "type": "checklist",
            "options": [
                {"points": 1, "text": "Has unit tests"},
            ],
        },
    ],
    where="test",
)


class LegacyCriteriaRequiredTests(ProjectEvaluationTestBase):
    def assert_nothing_saved(self):
        self.peer_review = fetch_fresh(self.peer_review)
        self.assertEqual(self.peer_review.state, PeerReviewState.TO_REVIEW.value)
        self.assertIsNone(self.peer_review.submitted_at)
        self.assertEqual(self.peer_review.note_to_peer or "", "")
        self.assertFalse(CriteriaResponse.objects.filter(review=self.peer_review).exists())

    def test_empty_review_is_not_submitted(self):
        response = self.post_eval_submit({"note_to_peer": ""})

        self.assertEqual(response.status_code, 200)
        self.assert_nothing_saved()

    def test_empty_review_shows_summary_and_an_error_beside_each_required_criterion(self):
        response = self.post_eval_submit({"note_to_peer": ""})

        self.assertContains(response, 'class="a11y-error-summary"')
        self.assertContains(response, "Your review was not submitted — 2 criteria to score")
        for criteria in (self.criteria1, self.criteria2):
            self.assertContains(
                response,
                f'<a href="#radio-{criteria.id}-1">Choose an option for '
                f"“{criteria.description}”.</a>",
                html=True,
            )
            self.assertContains(
                response,
                f'<p id="radio-{criteria.id}-error" class="a11y-error">'
                '<span class="sr-only">Error:</span> Choose one option.</p>',
                html=True,
            )
            self.assertContains(response, f'aria-describedby="radio-{criteria.id}-error"')
        # The checkbox criterion is optional: no error beside it.
        self.assertNotContains(response, f'id="radio-{self.criteria3.id}-error"')
        # The page reports the problem once, in the summary; no flash, no success.
        self.assertNotContains(response, "Thank you for submitting your evaluation")

    def test_one_missing_radio_keeps_the_posted_picks_and_text(self):
        post_data = self.review_post_data()
        del post_data[f"answer_{self.criteria2.id}"]

        response = self.post_eval_submit(post_data)

        self.assertEqual(response.status_code, 200)
        self.assert_nothing_saved()
        self.assertContains(response, "Your review was not submitted — 1 criterion to score")
        pairs = response.context["criteria_response_pairs"]
        picked = {
            criteria.id: [o["index"] for o in criteria.options if o["is_selected"]]
            for criteria, _response in pairs
        }
        self.assertEqual(
            picked,
            {self.criteria1.id: [1], self.criteria2.id: [], self.criteria3.id: [1, 3]},
        )
        self.assertEqual([c.missing for c, _r in pairs], [False, True, False])
        self.assertContains(response, "Well done!")

    def test_blank_radio_value_counts_as_unanswered(self):
        post_data = self.review_post_data(**{f"answer_{self.criteria1.id}": ""})

        response = self.post_eval_submit(post_data)

        self.assertEqual(response.status_code, 200)
        self.assert_nothing_saved()

    def test_checkbox_criterion_may_stay_empty(self):
        post_data = self.review_post_data()
        del post_data[f"answer_{self.criteria3.id}"]

        response = self.post_eval_submit(post_data)

        self.assertEqual(response.status_code, 302)
        self.peer_review = fetch_fresh(self.peer_review)
        self.assertEqual(self.peer_review.state, PeerReviewState.SUBMITTED.value)

    def test_submitted_review_cannot_be_updated_to_incomplete(self):
        self.post_eval_submit(self.review_post_data())
        post_data = self.review_post_data(note_to_peer="Changed my mind")
        del post_data[f"answer_{self.criteria1.id}"]

        response = self.post_eval_submit(post_data)

        self.assertEqual(response.status_code, 200)
        self.peer_review = fetch_fresh(self.peer_review)
        self.assertEqual(self.peer_review.state, PeerReviewState.SUBMITTED.value)
        self.assertEqual(self.peer_review.note_to_peer, "Well done!")
        stored = CriteriaResponse.objects.get(review=self.peer_review, criteria=self.criteria1)
        self.assertEqual(stored.answer, "1")

    def test_review_form_without_errors_has_no_summary(self):
        response = self.get_eval_submit_response()

        self.assertNotContains(response, 'class="a11y-error-summary"')
        self.assertNotContains(response, 'class="a11y-error"')


class YamlCriteriaRequiredTests(TestCase):
    def setUp(self):
        self.course = Course.objects.create(slug="ml-zoomcamp", title="ML Zoomcamp")
        self.cohort = Cohort.objects.create(
            course=self.course,
            identifier="2026",
            slug="ml-zoomcamp-2026",
            title="ML Zoomcamp 2026",
            project_passing_score=2,
        )
        now = timezone.now()
        self.project = Project.objects.create(
            course=self.cohort,
            slug="capstone",
            title="Capstone Project",
            submission_due_date=now - timedelta(days=2),
            peer_review_due_date=now + timedelta(days=5),
            number_of_peers_to_evaluate=1,
            state=ProjectState.PEER_REVIEWING.value,
            evaluation_criteria=YAML_CRITERIA,
        )
        submissions = []
        for name in ("student1", "student2"):
            student = User.objects.create_user(
                username=name, email=f"{name}@example.com", password="pw"
            )
            enrollment = Enrollment.objects.create(student=student, course=self.cohort)
            submissions.append(
                ProjectSubmission.objects.create(
                    project=self.project,
                    student=student,
                    enrollment=enrollment,
                    github_link=f"https://github.com/{name}/capstone",
                    commit_id="1234567",
                )
            )
        reviewed, reviewer = submissions
        self.student2 = reviewer.student
        self.review = PeerReview.objects.create(
            submission_under_evaluation=reviewed,
            reviewer=reviewer,
            note_to_peer="",
        )
        self.client.force_login(self.student2)
        self.eval_url = reverse(
            "cohort_projects_eval_submit",
            kwargs={
                "course_slug": self.course.slug,
                "cohort_identifier": self.cohort.identifier,
                "project_slug": self.project.slug,
                "review_id": self.review.id,
            },
        )

    def test_empty_review_is_rejected_with_errors_beside_the_scale_criterion(self):
        response = self.client.post(self.eval_url, {"note_to_peer": "Half done"})

        self.assertEqual(response.status_code, 200)
        self.review.refresh_from_db()
        self.assertEqual(self.review.state, PeerReviewState.TO_REVIEW.value)
        self.assertIsNone(self.review.submitted_at)
        # The rejected submit rolls back: not even a draft is stored.
        self.assertFalse(self.review.criteria_scores)
        self.assertEqual(self.review.note_to_peer, "")
        self.assertContains(response, "Your review was not submitted — 1 criterion to score")
        self.assertContains(
            response,
            '<a href="#criterion-problem-description-0">Choose an option for '
            "“Problem description”.</a>",
            html=True,
        )
        self.assertContains(
            response,
            '<p id="criterion-problem-description-error" class="a11y-error">'
            '<span class="sr-only">Error:</span> Choose one option.</p>',
            html=True,
        )
        # The bonus checklist is optional.
        self.assertNotContains(response, 'id="criterion-bonus-tests-error"')
        # What the learner typed and ticked is still in the form.
        self.assertContains(response, "Half done")

    def test_bonus_only_review_keeps_the_ticked_bonus_on_the_rejected_form(self):
        response = self.client.post(self.eval_url, {"criterion-bonus-tests": ["0"]})

        self.assertEqual(response.status_code, 200)
        rows = {row["id"]: row for row in response.context["evaluation_form"]["rows"]}
        self.assertTrue(rows["problem-description"]["missing"])
        self.assertTrue(rows["bonus-tests"]["options"][0]["checked"])
        self.review.refresh_from_db()
        self.assertEqual(self.review.state, PeerReviewState.TO_REVIEW.value)

    def test_complete_review_without_bonus_is_submitted(self):
        response = self.client.post(self.eval_url, {"criterion-problem-description": "1"})

        self.assertEqual(response.status_code, 302)
        self.review.refresh_from_db()
        self.assertEqual(self.review.state, PeerReviewState.SUBMITTED.value)
