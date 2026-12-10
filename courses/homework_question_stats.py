"""Per-question answer statistics of a scored homework.

Aggregated in SQL (intake 8885c3d4): one ``GROUP BY question, answer text``
returns each distinct answer with how often it was given and how often it was
correct, instead of every ``Answer`` row of the homework as a model instance
(about 77 ms of CPU per page miss in production, seconds on a large cohort).
The distinct answers come back in the order of their first submission, so the
free-form table orders ties exactly as the row-by-row count did.
"""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from community_base.coursework.answer_crypto import HomeworkAnswerCryptoError
from django.db.models import Count, Min, Q

from courses.homework_answer_resolution import report_unavailable_answer
from courses.models.homework import (
    Answer,
    Homework,
    Question,
)
from courses.views.homework_answer_formatting import (
    extract_selected_option_indexes,
)


@dataclass(frozen=True)
class ChoiceOptionStat:
    index: int
    label: str
    count: int
    pct: float
    is_correct: bool


@dataclass(frozen=True)
class QuestionStat:
    question_id: int
    text: str
    question_type: str
    answer_type: str | None
    correct: int
    total: int
    pct_correct: float | None
    choice_options: list[ChoiceOptionStat] | None
    free_form_values: list[tuple[str, int]] | None
    # The question's answer key could not be resolved: the distribution is
    # still shown, without marking a correct option.
    answer_key_unavailable: bool = False


#: One distinct answer of one question: ``(answer text, times given, times correct)``.
AnswerGroup = tuple[str | None, int, int]
AnswerGroups = dict[str, list[AnswerGroup]]


def answer_groups(homework: Homework) -> AnswerGroups:
    """Each question's distinct answers with their counts, in one grouped statement."""

    rows = (
        Answer.objects.filter(question__homework=homework)
        .values("question_id", "answer_text")
        .annotate(
            given=Count("id"),
            correct=Count("id", filter=Q(is_correct=True)),
            first=Min("id"),
        )
        .order_by("first")
    )
    groups: AnswerGroups = {}
    for row in rows:
        groups.setdefault(str(row["question_id"]), []).append(
            (row["answer_text"], row["given"], row["correct"])
        )
    return groups


def homework_question_stats(
    homework: Homework,
    *,
    questions: Sequence[Question] | None = None,
    groups: AnswerGroups | None = None,
) -> list[QuestionStat]:
    if questions is None:
        questions = list(Question.objects.filter(homework=homework).order_by("id"))
    if groups is None:
        groups = answer_groups(homework)
    return [
        _build_question_stat(question, groups.get(str(question.pk), [])) for question in questions
    ]


def _build_question_stat(question: Question, groups: list[AnswerGroup]) -> QuestionStat:
    total = sum(given for _text, given, _correct in groups)
    correct = sum(correct for _text, _given, correct in groups)
    pct_correct = round(correct / total * 100, 1) if total else None

    answer_key_unavailable = False
    if question.has_choice_answers():
        try:
            correct_indices = question.get_correct_answer_indices()
        except HomeworkAnswerCryptoError as error:
            report_unavailable_answer(question, error)
            correct_indices = set()
            answer_key_unavailable = True
        choice_options = _choice_distribution(question, groups, total, correct_indices)
        free_form_values = None
    else:
        choice_options = None
        free_form_values = _free_form_distribution(groups)

    return QuestionStat(
        question_id=question.id,
        text=question.text,
        question_type=question.question_type,
        answer_type=question.answer_type,
        correct=correct,
        total=total,
        pct_correct=pct_correct,
        choice_options=choice_options,
        free_form_values=free_form_values,
        answer_key_unavailable=answer_key_unavailable,
    )


def _choice_distribution(
    question: Question, groups: list[AnswerGroup], total: int, correct_indices: set[int]
) -> list[ChoiceOptionStat]:
    possible_answers = question.get_possible_answers()

    option_counter: Counter = Counter()
    for text, given, _correct in groups:
        for index in extract_selected_option_indexes(text):
            option_counter[index] += given

    options = []
    for index in range(1, len(possible_answers) + 1):
        label = possible_answers[index - 1]
        count = option_counter.get(index, 0)
        pct = round(count / total * 100, 1) if total else 0.0
        is_correct = index in correct_indices
        options.append(
            ChoiceOptionStat(
                index=index,
                label=label,
                count=count,
                pct=pct,
                is_correct=is_correct,
            )
        )
    return options


def _free_form_distribution(groups: list[AnswerGroup]) -> list[tuple[str, int]]:
    value_counter: Counter = Counter()
    for text, given, _correct in groups:
        stripped = (text or "").strip()
        if stripped:
            value_counter[stripped] += given
    return value_counter.most_common()
