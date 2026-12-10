"""Cohort-owned homework through the shared draft reader."""

from datetime import timedelta
from unittest import mock

from community_base.homework_steps.models import HomeworkDraft
from django.urls import reverse
from django.utils import timezone

from courses.models import HomeworkState
from courses.models.homework_solution import HomeworkSolution
from courses.tests.homework_view_base import HomeworkDetailViewTestBase, credentials
from courses.views.homework_steps import assignment_key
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

    def test_closed_homework_without_submission_never_previews_questions(self):
        # DTC also parks not-yet-published homework as closed: with nothing of
        # the learner's to show, the page keeps the one-notice classic view.
        self.set_state(HomeworkState.CLOSED.value)

        page = self.client.get(self.homework_url())

        self.assertTemplateNotUsed(page, "homework/steps.html")
        self.assertNotContains(page, self.question1.text)
        self.assertFalse(HomeworkDraft.objects.exists())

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
