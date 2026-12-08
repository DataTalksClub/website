"""Cohort-owned homework through the shared draft reader."""

from datetime import timedelta
from unittest import mock

from community_base.homework_steps.models import HomeworkDraft
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from core import db_router
from courses.models import Answer, Enrollment, HomeworkState, Submission
from courses.models.homework_solution import HomeworkSolution
from courses.tests.homework_view_base import HomeworkDetailViewTestBase, credentials
from courses.views.homework_steps import LEARNING_IN_PUBLIC_KEY, assignment_key
from courses.views.url_utils import cohort_url


class HomeworkStepsTests(HomeworkDetailViewTestBase):
    def setUp(self):
        super().setUp()
        self.homework.homework_url_field = False
        self.homework.learning_in_public_cap = 0
        self.homework.time_spent_lectures_field = False
        self.homework.time_spent_homework_field = False
        self.homework.faq_contribution_field = False
        self.homework.save()
        self.client.login(**credentials)

    def step_url(self, step):
        return reverse(
            "cohort_homework_step",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "homework_slug": self.homework.slug,
                "homework_step": step,
            },
        )

    def draft_token(self):
        return str(
            HomeworkDraft.objects.get(
                user=self.user, assignment_key=assignment_key(self.homework)
            ).token
        )

    def save(self, question, answer, revision, *, client=None):
        client = client or self.client
        return client.post(
            self.step_url(f"q-{question.pk}"),
            {
                "assignment_key": assignment_key(self.homework),
                "draft_token": self.draft_token(),
                "homework_step": f"q-{question.pk}",
                "revision": revision,
                "answer": answer,
                "intent": "save",
            },
        )

    def test_open_homework_shows_intro_and_single_question_steps_in_shell(self):
        self.homework.instructions_markdown = "## Before you start\n\nRead the course notes."
        self.homework.save(update_fields=["instructions_markdown"])
        intro = self.client.get(self.homework_url())
        self.assertEqual(intro.status_code, 200)
        self.assertTemplateUsed(intro, "homework/steps.html")
        self.assertContains(intro, "Introduction")
        self.assertContains(intro, "<h2>Before you start</h2>", html=True)
        self.assertContains(intro, "Review &amp; submit")
        self.assertContains(intro, self.course.title)
        self.assertContains(intro, f'href="{self.step_url("intro")}"')
        self.assertContains(intro, f'href="{self.step_url("review")}"')
        self.assertNotContains(intro, 'name="answer"')

        question = self.client.get(self.step_url(f"q-{self.question1.pk}"))
        self.assertContains(question, self.question1.text)
        self.assertContains(question, 'value="1"')
        self.assertNotContains(question, self.question2.text + "</legend>")
        self.assertEqual(Enrollment.objects.count(), 0)
        self.assertEqual(Submission.objects.count(), 0)

    def test_resuming_an_existing_draft_does_not_pin_the_learner_to_the_primary(self):
        """Only a GET that really writes (seeds the draft) sets the recent-write pin.

        get_or_create asks the router for the write alias for its lookup too;
        that alone must not move the page's reads or the next GETs off the
        standby (intake df83d0ef).
        """

        databases = {**db_router.settings.DATABASES, "replica": {}}
        with mock.patch.object(db_router.settings, "DATABASES", databases):
            first = self.client.get(self.homework_url())
            resumed = self.client.get(self.step_url(f"q-{self.question1.pk}"))

        self.assertEqual(first.status_code, 200)
        self.assertIn(db_router.READ_YOUR_OWN_WRITES_COOKIE, first.cookies)
        self.assertEqual(resumed.status_code, 200)
        self.assertNotIn(db_router.READ_YOUR_OWN_WRITES_COOKIE, resumed.cookies)
        self.assertTrue(
            HomeworkDraft.objects.filter(
                user=self.user, assignment_key=assignment_key(self.homework)
            ).exists()
        )

    def test_legacy_query_bookmark_redirects_to_canonical_path_and_keeps_cohort_context(self):
        response = self.client.get(
            f"{self.homework_url()}?homework_step=q-{self.question1.pk}"
            f"&cohort={self.course.identifier}"
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"],
            f"{self.step_url(f'q-{self.question1.pk}')}?cohort={self.course.identifier}",
        )

    def test_stale_query_bookmark_redirects_with_explanation(self):
        response = self.client.get(f"{self.homework_url()}?homework_step=removed-question")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"], f"{self.step_url(f'q-{self.question1.pk}')}?notice=changed"
        )

    def test_source_question_id_is_the_bookmarkable_step_key(self):
        self.question1.source_question_id = "capital.question"
        self.question1.source_content_id = "homework-source"
        self.question1.source_commit_sha = "a" * 40
        self.question1.source_checksum = "b" * 64
        self.question1.source_path = "homework/homework.yml"
        self.question1.save(
            update_fields=[
                "source_question_id",
                "source_content_id",
                "source_commit_sha",
                "source_checksum",
                "source_path",
            ]
        )

        step_url = self.step_url("capital.question")
        response = self.client.get(step_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.question1.text)
        saved = self.client.post(
            step_url,
            {
                "assignment_key": assignment_key(self.homework),
                "draft_token": self.draft_token(),
                "homework_step": "capital.question",
                "revision": 0,
                "answer": "2",
                "intent": "save",
            },
        )

        self.assertEqual(saved.status_code, 302)
        draft = HomeworkDraft.objects.get(
            user=self.user, assignment_key=assignment_key(self.homework)
        )
        self.assertEqual(draft.answers["capital.question"], "2")
        self.assertNotIn(f"q-{self.question1.pk}", draft.answers)

    def test_submitted_version_stays_accepted_when_a_draft_changes(self):
        self.create_submission_with_answers()
        self.client.get(self.homework_url())
        response = self.save(self.question1, "2", 0)
        self.assertEqual(response.status_code, 302)

        review = self.client.get(self.step_url("review"))

        self.assertContains(review, "Your submitted version remains accepted")
        self.assertContains(review, "Saved changes are a draft until you submit them.")
        self.assertEqual(self.submission.answer_set.get(question=self.question1).answer_text, "3")

    def test_answer_survives_new_session_without_submission_and_conflict_is_rejected(self):
        self.client.get(self.homework_url())
        first = self.save(self.question1, "2", 0)
        self.assertEqual(first.status_code, 302)
        second_client = Client()
        second_client.login(**credentials)
        resumed = second_client.get(self.step_url(f"q-{self.question1.pk}"))
        self.assertContains(resumed, 'value="2" checked')

        conflict = self.save(self.question1, "1", 0)
        self.assertEqual(conflict.status_code, 409)
        self.assertContains(conflict, 'value="1" checked', status_code=409)
        draft = HomeworkDraft.objects.get(
            user=self.user, assignment_key=assignment_key(self.homework)
        )
        self.assertEqual(draft.answers[f"q-{self.question1.pk}"], "2")
        self.assertEqual(Enrollment.objects.count(), 0)
        self.assertEqual(Submission.objects.count(), 0)
        self.assertEqual(Answer.objects.count(), 0)

    def test_review_final_submit_uses_existing_submission_and_clears_draft(self):
        self.client.get(self.homework_url())
        self.save(self.question1, "3", 0)
        self.save(self.question2, "answer from draft", 1)
        review = self.client.get(self.step_url("review"))
        self.assertContains(review, "answer from draft")
        self.assertEqual(Submission.objects.count(), 0)
        response = self.client.post(
            self.step_url("review"),
            {
                "assignment_key": assignment_key(self.homework),
                "draft_token": self.draft_token(),
                "homework_step": "review",
                "revision": 2,
                "intent": "submit",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], self.step_url("review"))
        submission = Submission.objects.get(student=self.user, homework=self.homework)
        self.assertEqual(submission.answer_set.get(question=self.question1).answer_text, "3")
        self.assertEqual(
            submission.answer_set.get(question=self.question2).answer_text, "answer from draft"
        )
        self.assertEqual(submission.answer_set.count(), 6)
        self.assertFalse(
            HomeworkDraft.objects.filter(
                user=self.user, assignment_key=assignment_key(self.homework)
            ).exists()
        )

    def test_final_submit_reads_each_row_once_inside_its_transaction(self):
        """Intake df83d0ef: every submit statement runs on the primary.

        The homework is re-read once (eligibility, reused by the submit), the
        enrollment once (enroll_learner), and full_clean runs no foreign-key
        existence queries.
        """

        self.client.get(self.homework_url())
        self.save(self.question1, "3", 0)
        self.save(self.question2, "answer from draft", 1)
        with CaptureQueriesContext(connection) as submit_queries:
            response = self.client.post(
                self.step_url("review"),
                {
                    "assignment_key": assignment_key(self.homework),
                    "draft_token": self.draft_token(),
                    "homework_step": "review",
                    "revision": 2,
                    "intent": "submit",
                },
            )
        self.assertEqual(response.status_code, 302)
        sql = [query["sql"] for query in submit_queries.captured_queries]
        homework_reads = [
            q for q in sql if q.startswith("SELECT") and 'FROM "courses_homework"' in q
        ]
        enrollment_reads = [
            q for q in sql if q.startswith("SELECT") and 'FROM "courses_enrollment"' in q
        ]
        # One eligibility read before the draft is locked, one inside the lock.
        self.assertEqual(len(homework_reads), 2, homework_reads)
        # One for the page context, one in enroll_learner.
        self.assertEqual(len(enrollment_reads), 2, enrollment_reads)
        self.assertFalse([q for q in sql if q.startswith('SELECT 1 AS "a"')])
        submission = Submission.objects.get(student=self.user, homework=self.homework)
        self.assertEqual(submission.answer_set.get(question=self.question1).answer_text, "3")
        self.assertTrue(Enrollment.objects.filter(student=self.user, course=self.course).exists())

    def test_blank_required_homework_url_cannot_be_submitted_from_review(self):
        self.homework.homework_url_field = True
        self.homework.save(update_fields=["homework_url_field"])
        self.client.get(self.homework_url())

        response = self.client.post(
            self.step_url("review"),
            {
                "assignment_key": assignment_key(self.homework),
                "draft_token": self.draft_token(),
                "homework_step": "review",
                "revision": 0,
                "intent": "submit",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "Homework URL is required.", status_code=400)
        self.assertFalse(Submission.objects.exists())
        self.assertTrue(
            HomeworkDraft.objects.filter(
                user=self.user, assignment_key=assignment_key(self.homework)
            ).exists()
        )

    def test_classic_post_invalidates_old_draft(self):
        self.client.get(self.homework_url())
        self.save(self.question1, "2", 0)
        response = self.client.post(self.homework_url(), self.answer_post_data())
        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            HomeworkDraft.objects.filter(
                user=self.user, assignment_key=assignment_key(self.homework)
            ).exists()
        )

    def test_closed_homework_rejects_stale_review_and_keeps_draft(self):
        self.client.get(self.homework_url())
        self.save(self.question1, "2", 0)
        self.homework.state = HomeworkState.CLOSED.value
        self.homework.save(update_fields=["state"])
        response = self.client.post(
            self.step_url("review"),
            {
                "assignment_key": assignment_key(self.homework),
                "draft_token": self.draft_token(),
                "homework_step": "review",
                "revision": 1,
                "intent": "submit",
            },
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Submission.objects.exists())
        self.assertTrue(
            HomeworkDraft.objects.filter(
                user=self.user, assignment_key=assignment_key(self.homework)
            ).exists()
        )

    def test_source_option_reorder_preserves_draft_choice_at_submit(self):
        self.question1.source_option_ids = ["paris", "london", "berlin"]
        self.question1.save(update_fields=["source_option_ids"])
        self.client.get(self.homework_url())
        self.save(self.question1, "paris", 0)
        self.question1.possible_answers = "London\nParis\nBerlin"
        self.question1.source_option_ids = ["london", "paris", "berlin"]
        self.question1.save(update_fields=["possible_answers", "source_option_ids"])
        question = self.client.get(self.step_url(f"q-{self.question1.pk}"))
        self.assertContains(question, 'value="paris" checked')
        response = self.client.post(
            self.step_url("review"),
            {
                "assignment_key": assignment_key(self.homework),
                "draft_token": self.draft_token(),
                "homework_step": "review",
                "revision": 1,
                "intent": "submit",
            },
        )
        self.assertEqual(response.status_code, 302)
        answer = Answer.objects.get(submission__student=self.user, question=self.question1)
        self.assertEqual(answer.answer_text, "2")

    def test_existing_submission_metadata_survives_one_question_update(self):
        self.create_submission_with_answers()
        self.submission.homework_link = "https://github.com/example/homework"
        self.submission.learning_in_public_links = ["https://example.org/progress"]
        self.submission.time_spent_lectures = 2.5
        self.submission.time_spent_homework = 4.0
        self.submission.problems_comments = "Original feedback"
        self.submission.faq_contribution_url = "https://github.com/DataTalksClub/faq/issues/281"
        self.submission.save()
        self.course.homework_problems_comments_field = True
        self.course.save(update_fields=["homework_problems_comments_field"])
        self.homework.homework_url_field = True
        self.homework.learning_in_public_cap = 2
        self.homework.time_spent_lectures_field = True
        self.homework.time_spent_homework_field = True
        self.homework.faq_contribution_field = True
        self.homework.due_date = timezone.now() - timedelta(days=1)
        self.homework.save()
        old_submitted_at = self.submission.submitted_at
        intro = self.client.get(self.homework_url())
        self.assertEqual(intro.status_code, 200)
        self.save(self.question1, "2", 0)
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.submitted_at, old_submitted_at)
        review = self.client.get(self.step_url("review"))
        self.assertContains(review, 'value="https://github.com/example/homework"')
        response = self.client.post(
            self.step_url("review"),
            {
                "assignment_key": assignment_key(self.homework),
                "draft_token": self.draft_token(),
                "homework_step": "review",
                "revision": 1,
                "intent": "submit",
                "final_homework_url": "https://github.com/example/homework",
                "final_time_spent_lectures": "2.5",
                "final_time_spent_homework": "4.0",
                "final_problems_comments": "Original feedback",
                "final_faq_contribution_url": "https://github.com/DataTalksClub/faq/issues/281",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.submission.refresh_from_db()
        self.assertEqual(
            Submission.objects.filter(student=self.user, homework=self.homework).count(), 1
        )
        self.assertEqual(self.submission.answer_set.get(question=self.question1).answer_text, "2")
        self.assertEqual(self.submission.homework_link, "https://github.com/example/homework")
        self.assertEqual(self.submission.learning_in_public_links, ["https://example.org/progress"])
        self.assertEqual(self.submission.time_spent_lectures, 2.5)
        self.assertEqual(self.submission.time_spent_homework, 4.0)
        self.assertEqual(self.submission.problems_comments, "Original feedback")
        self.assertEqual(
            self.submission.faq_contribution_url, "https://github.com/DataTalksClub/faq/issues/281"
        )

    def test_replayed_final_post_does_not_update_submission_twice(self):
        self.client.get(self.homework_url())
        self.save(self.question1, "1", 0)
        payload = {
            "assignment_key": assignment_key(self.homework),
            "draft_token": self.draft_token(),
            "homework_step": "review",
            "revision": 1,
            "intent": "submit",
        }
        first = self.client.post(self.step_url("review"), payload)
        self.assertEqual(first.status_code, 302)
        submission = Submission.objects.get(student=self.user, homework=self.homework)
        submitted_at = submission.submitted_at
        second = self.client.post(self.step_url("review"), payload)
        self.assertEqual(second.status_code, 409)
        submission.refresh_from_db()
        self.assertEqual(submission.submitted_at, submitted_at)
        self.assertEqual(
            Submission.objects.filter(student=self.user, homework=self.homework).count(), 1
        )


class HomeworkLearningInPublicStepTests(HomeworkDetailViewTestBase):
    def setUp(self):
        super().setUp()
        self.homework.homework_url_field = False
        self.homework.learning_in_public_cap = 2
        self.homework.time_spent_lectures_field = False
        self.homework.time_spent_homework_field = False
        self.homework.faq_contribution_field = False
        self.homework.save()
        self.client.login(**credentials)

    def step_url(self, step):
        return reverse(
            "cohort_homework_step",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "homework_slug": self.homework.slug,
                "homework_step": step,
            },
        )

    def draft(self):
        return HomeworkDraft.objects.get(
            user=self.user, assignment_key=assignment_key(self.homework)
        )

    def test_learning_in_public_is_its_own_step_not_final_fields(self):
        intro = self.client.get(self.homework_url())
        self.assertContains(intro, f'href="{self.step_url(LEARNING_IN_PUBLIC_KEY)}"')
        self.assertContains(intro, ">Learning in Public</a>")

        step = self.client.get(self.step_url(LEARNING_IN_PUBLIC_KEY))
        self.assertContains(step, "<h2>Learning in Public</h2>", html=True)
        self.assertContains(step, 'data-learning-public-links data-max-links="2"')
        self.assertContains(step, "community_base/homework_public_links.js")

        review = self.client.get(self.step_url("review"))
        self.assertNotContains(review, "final_learning_in_public_link")

    def test_links_answer_maps_to_submission_links(self):
        self.client.get(self.homework_url())
        draft = self.draft()
        saved = self.client.post(
            self.step_url(LEARNING_IN_PUBLIC_KEY),
            {
                "assignment_key": assignment_key(self.homework),
                "draft_token": str(draft.token),
                "homework_step": LEARNING_IN_PUBLIC_KEY,
                "revision": 0,
                "answer": "https://example.org/one\n\n  https://example.org/two  ",
                "intent": "save",
            },
        )
        self.assertEqual(saved.status_code, 302)
        response = self.client.post(
            self.step_url("review"),
            {
                "assignment_key": assignment_key(self.homework),
                "draft_token": str(draft.token),
                "homework_step": "review",
                "revision": 1,
                "intent": "submit",
            },
        )
        self.assertEqual(response.status_code, 302)
        submission = Submission.objects.get(student=self.user, homework=self.homework)
        self.assertEqual(
            submission.learning_in_public_links,
            ["https://example.org/one", "https://example.org/two"],
        )

    def test_existing_links_seed_the_step(self):
        self.create_submission_with_answers()
        self.submission.learning_in_public_links = ["https://example.org/a"]
        self.submission.save()
        step = self.client.get(self.step_url(LEARNING_IN_PUBLIC_KEY))
        self.assertContains(step, "https://example.org/a</textarea>")

    def test_disabled_learning_in_public_has_no_step_and_keeps_links(self):
        self.create_submission_with_answers()
        self.submission.learning_in_public_links = ["https://example.org/kept"]
        self.submission.save()
        enrollment = self.submission.enrollment or Enrollment.objects.create(
            student=self.user, course=self.course
        )
        enrollment.disable_learning_in_public = True
        enrollment.save()
        self.submission.enrollment = enrollment
        self.submission.save()

        intro = self.client.get(self.homework_url())
        self.assertNotContains(intro, self.step_url(LEARNING_IN_PUBLIC_KEY))
        response = self.client.post(
            self.step_url("review"),
            {
                "assignment_key": assignment_key(self.homework),
                "draft_token": str(self.draft().token),
                "homework_step": "review",
                "revision": 0,
                "intent": "submit",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.learning_in_public_links, ["https://example.org/kept"])


class HomeworkStepCheckMarkTests(HomeworkDetailViewTestBase):
    def setUp(self):
        super().setUp()
        self.homework.learning_in_public_cap = 0
        self.homework.save()
        self.client.login(**credentials)

    def step_url(self, step):
        return reverse(
            "cohort_homework_step",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "homework_slug": self.homework.slug,
                "homework_step": step,
            },
        )

    def test_answered_draft_steps_carry_a_check_and_accessible_label(self):
        self.client.get(self.homework_url())
        draft = HomeworkDraft.objects.get(
            user=self.user, assignment_key=assignment_key(self.homework)
        )
        self.client.post(
            self.step_url(f"q-{self.question1.pk}"),
            {
                "assignment_key": assignment_key(self.homework),
                "draft_token": str(draft.token),
                "homework_step": f"q-{self.question1.pk}",
                "revision": 0,
                "answer": "2",
                "intent": "save",
            },
        )

        page = self.client.get(self.step_url(f"q-{self.question2.pk}"))
        html = page.content.decode()
        answered = (
            f'<a href="{self.step_url(f"q-{self.question1.pk}")}" data-step-done="true">'
            '<span class="homework-step-check" aria-hidden="true">✓</span>'
            'Question 1<span class="sr-only">, answered</span></a>'
        )
        self.assertIn(answered, html)
        current_url = self.step_url(f"q-{self.question2.pk}")
        self.assertIn(f'<a href="{current_url}" aria-current="step">Question 2</a>', html)
        self.assertEqual(html.count(", answered</span>"), 1)


RESULT_ANY = '<div class="homework-question-result"'
RESULT_CORRECT = '<div class="homework-question-result" data-correct="true">'
RESULT_INCORRECT = '<div class="homework-question-result" data-correct="false">'


class HomeworkClosedAndScoredStepperTests(HomeworkDetailViewTestBase):
    """Closed and scored homework read as the stepper, never the one-page form."""

    def setUp(self):
        super().setUp()
        self.homework.homework_url_field = False
        self.homework.learning_in_public_cap = 0
        self.homework.time_spent_lectures_field = False
        self.homework.time_spent_homework_field = False
        self.homework.faq_contribution_field = False
        self.homework.save()
        self.client.login(**credentials)

    def step_url(self, step):
        return reverse(
            "cohort_homework_step",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "homework_slug": self.homework.slug,
                "homework_step": step,
            },
        )

    def set_state(self, state):
        self.homework.state = state
        self.homework.save(update_fields=["state"])

    def test_closed_homework_shows_accepted_submission_read_only(self):
        self.create_submission_with_answers()
        self.set_state(HomeworkState.CLOSED.value)

        review = self.client.get(self.homework_url())
        self.assertTemplateUsed(review, "homework/steps.html")
        self.assertContains(review, "Accepted submission")
        self.assertContains(review, "Submitted ")
        self.assertNotContains(review, 'value="submit"')
        self.assertNotContains(review, "Correct answer:")
        self.assertNotContains(review, RESULT_ANY)

        question = self.client.get(self.step_url(f"q-{self.question1.pk}"))
        self.assertContains(question, '<fieldset class="homework-step-fieldset" disabled>')
        self.assertContains(question, 'value="3" checked')
        self.assertNotContains(question, 'name="next_step"')
        self.assertContains(question, f'href="{self.step_url(f"q-{self.question2.pk}")}"')
        self.assertNotContains(question, "Correct answer:")

    def test_closed_homework_without_submission_never_previews_questions(self):
        # DTC also parks not-yet-published homework as closed: with nothing of
        # the learner's to show, the page keeps the one-notice classic view.
        self.set_state(HomeworkState.CLOSED.value)

        page = self.client.get(self.homework_url())

        self.assertTemplateNotUsed(page, "homework/steps.html")
        self.assertNotContains(page, self.question1.text)
        self.assertFalse(HomeworkDraft.objects.exists())

    def test_closed_homework_with_only_a_draft_shows_the_unsent_draft(self):
        self.client.get(self.homework_url())
        draft = HomeworkDraft.objects.get(
            user=self.user, assignment_key=assignment_key(self.homework)
        )
        self.client.post(
            self.step_url(f"q-{self.question1.pk}"),
            {
                "assignment_key": assignment_key(self.homework),
                "draft_token": str(draft.token),
                "homework_step": f"q-{self.question1.pk}",
                "revision": 0,
                "answer": "2",
                "intent": "save",
            },
        )
        self.set_state(HomeworkState.CLOSED.value)

        review = self.client.get(self.step_url("review"))

        self.assertContains(review, "Saved draft — not submitted")
        self.assertNotContains(review, 'value="submit"')

    def test_scored_homework_reveals_results_beside_accepted_answers(self):
        # Question 1 correct (Paris), question 4 wrong (5 instead of 7).
        self.create_submission_with_answers()
        self.submission.answer_set.filter(question=self.question1).update(answer_text="1")
        self.submission.answer_set.filter(question=self.question4).update(answer_text="1")
        self.set_state(HomeworkState.SCORED.value)

        review = self.client.get(self.step_url("review"))
        self.assertContains(review, "Accepted submission")
        self.assertContains(review, RESULT_CORRECT)
        self.assertContains(review, RESULT_INCORRECT)
        self.assertContains(review, "Correct answer: 7")

        question = self.client.get(self.step_url(f"q-{self.question1.pk}"))
        self.assertContains(question, RESULT_CORRECT)
        self.assertContains(question, "Correct answer: Paris")

    def test_open_homework_never_reveals_results(self):
        self.create_submission_with_answers()

        review = self.client.get(self.step_url("review"))

        self.assertNotContains(review, RESULT_ANY)
        self.assertNotContains(review, "Correct answer:")
        self.assertContains(review, 'value="submit"')

    def test_scored_homework_without_submission_keeps_the_answer_key_page(self):
        self.set_state(HomeworkState.SCORED.value)

        page = self.client.get(self.homework_url())

        self.assertTemplateNotUsed(page, "homework/steps.html")
        self.assertContains(page, "This homework was scored without a submission from you.")


class HomeworkStepSharedReadsTests(HomeworkDetailViewTestBase):
    """Intake df83d0ef: per-request reads a learner pays while stepping through."""

    def setUp(self):
        super().setUp()
        self.client.login(**credentials)
        self.step = f"q-{self.question1.pk}"
        self.url = reverse(
            "cohort_homework_step",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "homework_slug": self.homework.slug,
                "homework_step": self.step,
            },
        )

    @staticmethod
    def tables(captured):
        return " ".join(query["sql"] for query in captured.captured_queries)

    def test_warm_step_get_and_save_skip_catalogue_and_profile_reads(self):
        self.assertEqual(self.client.get(self.url).status_code, 200)
        with CaptureQueriesContext(connection) as get_queries:
            response = self.client.get(self.url)
        self.assertContains(response, self.question1.text)
        sql = self.tables(get_queries)
        for table in (
            '"courses_homework"',
            '"courses_question"',
            '"courses_cohortsharedmodule"',
            '"courses_homeworksolution"',
            '"accounts_ext_identitystate"',
            '"courses_learnerprofile"',
        ):
            self.assertNotIn(f"FROM {table}", sql, table)
        # session, user, submission, enrollment, draft (one routed read, no
        # get_or_create lookup on the primary: community-base v0.5.44).
        self.assertLessEqual(len(get_queries), 5)
        self.assertEqual(sql.count('FROM "cb_homework_steps_homeworkdraft"'), 1)

        draft = HomeworkDraft.objects.get(
            user=self.user, assignment_key=assignment_key(self.homework)
        )
        with CaptureQueriesContext(connection) as post_queries:
            saved = self.client.post(
                self.url,
                {
                    "assignment_key": assignment_key(self.homework),
                    "draft_token": str(draft.token),
                    "homework_step": self.step,
                    "revision": draft.revision,
                    "answer": "1",
                    "intent": "save",
                },
            )
        self.assertEqual(saved.status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(draft.answers[self.step], "1")
        sql = self.tables(post_queries)
        # The save re-reads only the homework's open/closed state, fresh.
        self.assertEqual(sql.count('FROM "courses_homework"'), 1)
        self.assertNotIn('FROM "courses_question"', sql)
        # One routed draft read and the revision-checked UPDATE; no exists()
        # probe, no get_or_create lookups and no read-back (intake df83d0ef).
        self.assertEqual(sql.count('FROM "cb_homework_steps_homeworkdraft"'), 1)
        self.assertEqual(sql.count('UPDATE "cb_homework_steps_homeworkdraft"'), 1)
        self.assertLessEqual(len(post_queries), 7)

    def test_question_edit_reaches_the_next_render(self):
        self.client.get(self.url)
        self.question1.text = "Which capital is the renamed question about?"
        self.question1.save()

        self.assertContains(self.client.get(self.url), "renamed question")

    def test_solution_link_follows_publish_at_without_a_write(self):
        HomeworkSolution.objects.create(
            homework=self.homework,
            markdown="Solution",
            published=False,
            publish_at=timezone.now() + timedelta(hours=1),
        )
        classic = f"{self.homework_url()}?homework_view=classic"
        solution = cohort_url(
            self.course, "cohort_homework_solution", homework_slug=self.homework.slug
        )
        self.assertNotContains(self.client.get(classic), solution)

        later = timezone.now() + timedelta(hours=2)
        with mock.patch("courses.views.homework_context.timezone.now", return_value=later):
            self.assertContains(self.client.get(classic), solution)
