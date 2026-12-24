from community_base.homework_steps.models import HomeworkDraft
from django.urls import reverse

from courses.homework_score_calculation import update_score
from courses.models.cohort import Enrollment
from courses.models.homework import Answer, AnswerTypes, Question, Submission
from courses.tests.test_module_homework import EmbeddedHomeworkTestCase
from courses.views.homework_steps import assignment_key

FLOAT_CASES = (
    ("Median baseline train accuracy: 0.81", "0.81"),
    ("Population std of baseline train loss = 0.139", "0.139"),
    ("Mean of augmented evaluation loss = 0.576", "0.576"),
    ("Mean of last five augmented evaluation accuracies = 0.72", "0.72"),
)
FLOAT_ERROR = "Enter just the number, for example 0.81, without words or units."
INTEGER_ERROR = "Enter just a whole number, for example 42, without words or units."


class HomeworkNumericValidationTests(EmbeddedHomeworkTestCase):
    def setUp(self):
        super().setUp()
        Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        self.client.force_login(self.learner)
        self.floats = [
            self._numeric_question(AnswerTypes.FLOAT, correct) for _, correct in FLOAT_CASES
        ]
        self.integer = self._numeric_question(AnswerTypes.INTEGER, "42")

    def _numeric_question(self, answer_type, correct):
        return Question.objects.create(
            homework=self.homework,
            text="Enter the result.",
            question_type="FF",
            answer_type=answer_type.value,
            correct_answer=correct,
            scores_for_correct_answer=1,
        )

    def _draft(self):
        return self.client.get(self.homework_page()).context["embedded_draft"]

    def _autosave(self, draft, question, answer):
        return self.client.post(
            self.save_url(self.key(question)),
            {"draft_token": str(draft.token), "revision": draft.revision, "answer": answer},
        )

    def _post_form(self, draft, intent, answers):
        payload = {"draft_token": str(draft.token), "intent": intent}
        for question, value in answers:
            key = self.key(question)
            payload[f"present-{key}"] = "1"
            payload[f"answer-{key}"] = value
        return self.client.post(self.homework_page(), payload, follow=True)

    def test_draft_autosave_refuses_four_notebook_sentences_and_accepts_bare_numbers(self):
        for question, (sentence, correct) in zip(self.floats, FLOAT_CASES, strict=True):
            with self.subTest(sentence=sentence):
                draft = self._draft()
                rejected = self._autosave(draft, question, sentence)
                self.assertEqual(rejected.status_code, 400)
                self.assertEqual(rejected.json()["error"], FLOAT_ERROR)
                saved = self._autosave(draft, question, correct)
                self.assertEqual(saved.status_code, 200, saved.content)
        draft = HomeworkDraft.objects.get(user=self.learner)
        self.assertEqual(
            {key: value for key, value in draft.answers.items() if value},
            {
                self.key(question): correct
                for question, (_, correct) in zip(self.floats, FLOAT_CASES, strict=True)
            },
        )

    def test_draft_form_and_submit_refuse_four_notebook_sentences_and_keep_other_answers(self):
        invalid = list(zip(self.floats, (sentence for sentence, _ in FLOAT_CASES), strict=True))
        good = [
            (self.choice, "2"),
            (self.free_form, "A notebook sentence = 0.81."),
            (self.integer, "+42"),
        ]
        for intent in ("save", "submit"):
            with self.subTest(intent=intent):
                response = self._post_form(self._draft(), intent, invalid + good)
                self.assertContains(response, FLOAT_ERROR, count=4)
                self.assertFalse(Submission.objects.filter(student=self.learner).exists())
                draft = HomeworkDraft.objects.get(user=self.learner)
                self.assertEqual(
                    {key: value for key, value in draft.answers.items() if value},
                    {self.key(question): value for question, value in good},
                )

        corrected = list(zip(self.floats, (correct for _, correct in FLOAT_CASES), strict=True))
        self._post_form(self._draft(), "submit", corrected)
        submission = Submission.objects.get(student=self.learner)
        answers = list(Answer.objects.filter(submission=submission).select_related("question"))
        self.assertEqual(
            {answer.question_id: answer.answer_text for answer in answers},
            {question.pk: value for question, value in good + corrected},
        )
        update_score(submission, answers)
        verdicts = {answer.question_id: answer.is_correct for answer in answers}
        self.assertTrue(all(verdicts[question.pk] for question in self.floats))
        self.assertTrue(verdicts[self.integer.pk])
        self.assertEqual(submission.questions_score, 5 + self.choice.scores_for_correct_answer)

    def test_submit_refuses_invalid_numeric_answer_already_in_draft(self):
        draft = HomeworkDraft.objects.create(
            user=self.learner,
            assignment_key=assignment_key(self.homework),
            answers={self.key(self.floats[0]): FLOAT_CASES[0][0]},
        )
        response = self._post_form(draft, "submit", [])
        self.assertContains(response, FLOAT_ERROR)
        self.assertFalse(Submission.objects.filter(student=self.learner).exists())
        draft.refresh_from_db()
        self.assertEqual(draft.answers[self.key(self.floats[0])], FLOAT_CASES[0][0])

    def test_autosave_accepts_float_parser_forms_and_rejects_non_integer(self):
        for value in (".81", "1e-3", "1_000.0"):
            with self.subTest(value=value):
                response = self._autosave(self._draft(), self.floats[0], value)
                self.assertEqual(response.status_code, 200, response.content)
        response = self._autosave(self._draft(), self.integer, "42.0")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], INTEGER_ERROR)
        self.assertEqual(self._autosave(self._draft(), self.integer, " +42 ").status_code, 200)

    def test_classic_submission_refuses_sentences_and_rebinds_other_answers(self):
        self.course.embedded_homework = False
        self.course.save(update_fields=["embedded_homework"])
        payload = {
            f"answer_{question.pk}": sentence
            for question, (sentence, _) in zip(self.floats, FLOAT_CASES, strict=True)
        }
        payload[f"answer_{self.choice.pk}"] = "2"
        payload[f"answer_{self.free_form.pk}"] = "A notebook sentence = 0.81."
        response = self.client.post(self.cohort_homework_page(), payload)
        self.assertContains(response, FLOAT_ERROR, count=4)
        self.assertContains(response, 'value="A notebook sentence = 0.81."')
        self.assertFalse(Submission.objects.filter(student=self.learner).exists())
        for question, (_, correct) in zip(self.floats, FLOAT_CASES, strict=True):
            payload[f"answer_{question.pk}"] = correct
        self.client.post(self.cohort_homework_page(), payload)
        submission = Submission.objects.get(student=self.learner)
        self.assertEqual(
            {
                f"answer_{answer.question_id}": answer.answer_text
                for answer in submission.answer_set.all()
                if answer.answer_text
            },
            payload,
        )

    def test_cohort_step_refuses_invalid_number_and_keeps_draft(self):
        question = self.floats[0]
        key = self.key(question)
        draft = HomeworkDraft.objects.create(
            user=self.learner,
            assignment_key=assignment_key(self.homework),
            answers={self.key(self.free_form): "Keep this answer", key: ".8"},
        )
        url = reverse(
            "cohort_homework_step",
            args=[self.course.slug, self.cohort_2026.identifier, self.homework.slug, key],
        )
        payload = {
            "assignment_key": draft.assignment_key,
            "homework_step": key,
            "intent": "save",
            "draft_token": str(draft.token),
            "revision": draft.revision,
            "answer": FLOAT_CASES[0][0],
        }
        response = self.client.post(url, payload)
        self.assertContains(response, FLOAT_ERROR, status_code=400)
        draft.refresh_from_db()
        self.assertEqual(draft.answers[key], ".8")
        self.assertEqual(draft.answers[self.key(self.free_form)], "Keep this answer")

        payload["answer"] = "0.81"
        response = self.client.post(url, payload)
        self.assertEqual(response.status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(draft.answers[key], "0.81")
