from django.test import SimpleTestCase

from courses.models import Question
from courses.views.homework_steps import _step_question


class HomeworkQuestionCacheTests(SimpleTestCase):
    def test_descriptor_tracks_edits_even_when_question_id_is_unchanged(self):
        question = Question(
            pk=42,
            text="Choose a group",
            question_type="MC",
            possible_answers="A\nB",
            source_option_ids=["a", "b"],
        )
        original = _step_question(question)
        self.assertIs(_step_question(question), original)
        question.text = "Choose all groups"
        self.assertEqual(_step_question(question).prompt, question.text)
        question.question_type = "CB"
        self.assertEqual(_step_question(question).type, "checkbox")
        question.possible_answers = "A\nC"
        self.assertEqual(_step_question(question).options[1].label, "C")
        question.source_option_ids = ["a", "c"]
        self.assertEqual(_step_question(question).options[1].key, "c")
        question.source_question_id = "groups"
        self.assertEqual(_step_question(question).key, "groups")
        self.assertEqual(original.options[1].key, "b")
