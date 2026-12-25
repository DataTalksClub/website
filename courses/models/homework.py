from enum import Enum

from community_base.coursework import stat_display as display
from django.db import models
from django.core.validators import URLValidator
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.utils import timezone

from .timing import TimingOwner

from .cohort import Cohort, Enrollment
from courses.curriculum_source_validators import validate_source_path
from courses.validators.custom_url_validators import validate_url_200
from .curriculum_import import (
    SOURCE_STABLE_ID_PATTERN,
    SourceProvenanceModel,
    source_provenance_constraint,
    source_stable_id_validator,
)

User = get_user_model()


class HomeworkState(Enum):
    CLOSED = "CL"
    OPEN = "OP"
    SCORED = "SC"


def _build_homework_state_choices():
    choices = []
    for state in HomeworkState:
        choice = (state.value, state.name)
        choices.append(choice)
    return choices


HOMEWORK_STATE_CHOICES = _build_homework_state_choices()


class Homework(TimingOwner, SourceProvenanceModel):
    slug = models.SlugField(blank=False)

    course = models.ForeignKey(Cohort, on_delete=models.CASCADE)

    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    instructions_markdown = models.TextField(blank=True)
    instructions_source_path = models.CharField(
        max_length=1024,
        blank=True,
        default="",
        validators=[validate_source_path],  # stable module: see the migration
        help_text=(
            "Repository path of the Markdown file the instructions were imported from."
        ),
    )
    instructions_url = models.URLField(
        blank=True,
        null=True,
        validators=[URLValidator(schemes=["http", "https"])],
        help_text="Optional link to the homework instructions.",
    )
    due_date = models.DateTimeField()
    opens_at = models.DateTimeField(null=True, blank=True)

    learning_in_public_cap = models.IntegerField(default=7)

    homework_url_field = models.BooleanField(
        default=True, help_text="Include field for homework URL"
    )
    time_spent_lectures_field = models.BooleanField(
        default=True,
        help_text="Include field for time spent on lectures",
    )
    time_spent_homework_field = models.BooleanField(
        default=True,
        help_text="Include field for time spent on homework",
    )

    faq_contribution_field = models.BooleanField(
        default=True, help_text="Include field for FAQ contributions"
    )

    state = models.CharField(
        max_length=2,
        choices=HOMEWORK_STATE_CHOICES,
        default=HomeworkState.OPEN.value,
    )

    def is_scored(self):
        return self.state == HomeworkState.SCORED.value

    class Meta:
        unique_together = ("course", "slug")
        constraints = [
            source_provenance_constraint(name="courses_homework_source_complete"),
            models.UniqueConstraint(
                fields=("course", "source_content_id"),
                condition=models.Q(source_content_id__isnull=False),
                name="courses_homework_source_content_uq",
            ),
        ]

    def __str__(self):
        return f"{self.course.title} - {self.title}"


class QuestionTypes(Enum):
    MULTIPLE_CHOICE = "MC"
    FREE_FORM = "FF"
    FREE_FORM_LONG = "FL"
    CHECKBOXES = "CB"


class AnswerTypes(Enum):
    ANY = "ANY"
    EXACT_STRING = "EXS"
    CONTAINS_STRING = "CTS"


QUESTION_ANSWER_DELIMITER = "\n"


class Question(SourceProvenanceModel):
    homework = models.ForeignKey(Homework, on_delete=models.CASCADE)
    text = models.TextField()

    QUESTION_TYPES = (
        (QuestionTypes.MULTIPLE_CHOICE.value, "Multiple Choice"),
        (QuestionTypes.FREE_FORM.value, "Free Form"),
        (QuestionTypes.FREE_FORM_LONG.value, "Free Form Long"),
        (QuestionTypes.CHECKBOXES.value, "Checkboxes"),
    )
    question_type = models.CharField(
        max_length=2, choices=QUESTION_TYPES
    )

    ANSWER_TYPES = (
        (AnswerTypes.ANY.value, "Any"),
        (AnswerTypes.EXACT_STRING.value, "Exact String"),
        (AnswerTypes.CONTAINS_STRING.value, "Contains String"),
    )
    answer_type = models.CharField(
        max_length=3, choices=ANSWER_TYPES, blank=True, null=True
    )

    possible_answers = models.TextField(blank=True, null=True)
    correct_answer = models.TextField(blank=True, null=True)
    source_question_id = models.SlugField(  # noqa: DJ001 -- null identifies DB-managed rows.
        max_length=128,
        null=True,
        blank=True,
        validators=[source_stable_id_validator],
    )
    source_option_ids = models.JSONField(null=True, blank=True)
    answer_envelope = models.JSONField(null=True, blank=True)

    SOURCE_IDENTITY_FIELDS = ("source_content_id", "source_question_id")

    scores_for_correct_answer = models.IntegerField(default=1)

    #: The shared lesson this question belongs beside, when the course
    #: repository anchors it (``lesson:`` in the homework manifest). An
    #: anchored question also renders on that lesson page; the question text
    #: itself stays on this one row.
    lesson = models.ForeignKey(
        "courses.SharedLesson",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="anchored_questions",
    )

    def clean(self):
        super().clean()
        if self.source_option_ids is not None:
            if (
                not isinstance(self.source_option_ids, list)
                or not self.source_option_ids
                or any(
                    not isinstance(option_id, str) or not option_id
                    for option_id in self.source_option_ids
                )
                or len(set(self.source_option_ids)) != len(self.source_option_ids)
            ):
                raise ValidationError(
                    {"source_option_ids": "Source option IDs must be unique strings."}
                )
        if self.answer_envelope is not None and not isinstance(self.answer_envelope, dict):
            raise ValidationError({"answer_envelope": "Answer envelope must be an object."})

    def get_possible_answers(self):
        if not self.possible_answers:
            return []

        possible_answers = []
        raw_answers = self.possible_answers.split(QUESTION_ANSWER_DELIMITER)
        for raw_answer in raw_answers:
            possible_answer = raw_answer.strip()
            possible_answers.append(possible_answer)
        return possible_answers

    def has_choice_answers(self):
        return self.question_type in {
            QuestionTypes.CHECKBOXES.value,
            QuestionTypes.MULTIPLE_CHOICE.value,
        }

    def accepts_any_answer(self) -> bool:
        if self.answer_type != AnswerTypes.ANY.value:
            return False
        # Choice questions with a key always grade by their options.
        return not self.has_choice_answers() or not (
            (self.correct_answer or "").strip() or self.answer_envelope
        )

    def _correct_answer_index_tokens(self):
        # Blank segments (e.g. ",1,3" saved by a staff form that posted a
        # hidden empty input next to the checkboxes) are ignored instead of
        # crashing int("") (CMP c2df172).
        correct_answer = self.resolved_correct_answer()
        if not correct_answer:
            return []
        tokens = []
        for index_raw in correct_answer.split(","):
            token = index_raw.strip()
            if token:
                tokens.append(token)
        return tokens

    def zero_based_correct_answer_indices(self):
        indices = []
        for token in self._correct_answer_index_tokens():
            index = int(token) - 1
            indices.append(index)
        return indices

    def get_choice_correct_answer(self):
        possible_answers = self.get_possible_answers()
        correct_answers = set()
        correct_answer_indices = self.zero_based_correct_answer_indices()
        for index in correct_answer_indices:
            correct_answer = possible_answers[index]
            correct_answers.add(correct_answer)
        return correct_answers

    def get_correct_answer(self):
        if self.has_choice_answers():
            return self.get_choice_correct_answer()

        return self.resolved_correct_answer()

    def get_correct_answer_indices(self):
        indices = set()
        for token in self._correct_answer_index_tokens():
            index = int(token)
            indices.add(index)
        return indices

    def resolved_correct_answer(self):
        from courses.homework_answer_resolution import resolve_correct_answer

        return resolve_correct_answer(self)

    def __str__(self):
        return f"{self.homework.course.title} / {self.homework.title} - {self.text}"

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(answer_type__in=("FLT", "INT")),
                name="courses_question_no_numeric_answers",
            ),
            source_provenance_constraint(
                name="courses_question_source_complete",
                identity_fields=("source_content_id", "source_question_id"),
            ),
            models.UniqueConstraint(
                fields=("homework", "source_content_id"),
                condition=models.Q(source_content_id__isnull=False),
                name="courses_question_source_content_uq",
            ),
            models.UniqueConstraint(
                fields=("homework", "source_question_id"),
                condition=models.Q(source_question_id__isnull=False),
                name="courses_question_source_stable_uq",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(source_question_id__isnull=True)
                    | models.Q(source_question_id__regex=SOURCE_STABLE_ID_PATTERN)
                ),
                name="courses_question_source_stable_ck",
            ),
        ]


class Submission(models.Model):
    homework = models.ForeignKey(Homework, on_delete=models.CASCADE)
    student = models.ForeignKey(User, on_delete=models.CASCADE)
    enrollment = models.ForeignKey(Enrollment, on_delete=models.CASCADE)

    homework_link = models.URLField(
        blank=True,
        null=True,
        validators=[
            URLValidator(schemes=["http", "https", "git"]),
            validate_url_200,
        ],
    )
    learning_in_public_links = models.JSONField(
        blank=True,
        null=True,
        help_text="Links where students talk about the course",
    )
    time_spent_lectures = models.FloatField(
        null=True,
        blank=True,
        help_text="Time spent on lectures and reading (in hours)",
    )
    time_spent_homework = models.FloatField(
        null=True,
        blank=True,
        help_text="Time spent on homework (in hours)",
    )
    problems_comments = models.TextField(
        blank=True, help_text="Any problems, comments, or feedback"
    )
    faq_contribution = models.TextField(
        blank=True, help_text="Contribution to FAQ"
    )
    faq_contribution_url = models.URLField(
        blank=True,
        null=True,
        help_text="Pull request or issue URL for the FAQ contribution",
    )

    submitted_at = models.DateTimeField(default=timezone.now)

    questions_score = models.IntegerField(default=0)
    faq_score = models.IntegerField(default=0)
    learning_in_public_score = models.IntegerField(default=0)
    total_score = models.IntegerField(default=0)

    def __str__(self):
        return f"{self.student}'s submission for {self.homework.title}"


class Answer(models.Model):
    submission = models.ForeignKey(Submission, on_delete=models.CASCADE)
    question = models.ForeignKey(Question, on_delete=models.CASCADE)
    answer_text = models.TextField(blank=True, null=True)

    is_correct = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("submission", "question"),
                name="courses_answer_submission_question_uq",
            ),
        ]

    def __str__(self):
        return f"Answer id={self.id} for {self.question}"


class HomeworkStatistics(models.Model):
    homework = models.OneToOneField(
        Homework, on_delete=models.CASCADE, related_name="statistics"
    )

    total_submissions = models.IntegerField(default=0)
    # Null marks a row the worker has yet to aggregate.
    answer_groups = models.JSONField(null=True, editable=False)

    # Fields for questions_score
    min_questions_score = models.IntegerField(null=True, blank=True)
    max_questions_score = models.IntegerField(null=True, blank=True)
    avg_questions_score = models.FloatField(null=True, blank=True)
    median_questions_score = models.FloatField(null=True, blank=True)
    q1_questions_score = models.FloatField(null=True, blank=True)
    q3_questions_score = models.FloatField(null=True, blank=True)

    # Fields for total_score
    min_total_score = models.IntegerField(null=True, blank=True)
    max_total_score = models.IntegerField(null=True, blank=True)
    avg_total_score = models.FloatField(null=True, blank=True)
    median_total_score = models.FloatField(null=True, blank=True)
    q1_total_score = models.FloatField(null=True, blank=True)
    q3_total_score = models.FloatField(null=True, blank=True)

    # Fields for learning_in_public_score
    min_learning_in_public_score = models.IntegerField(null=True, blank=True)
    max_learning_in_public_score = models.IntegerField(null=True, blank=True)
    avg_learning_in_public_score = models.FloatField(null=True, blank=True)
    median_learning_in_public_score = models.FloatField(null=True, blank=True)
    q1_learning_in_public_score = models.FloatField(null=True, blank=True)
    q3_learning_in_public_score = models.FloatField(null=True, blank=True)

    # Fields for time_spent_lectures
    min_time_spent_lectures = models.FloatField(null=True, blank=True)
    max_time_spent_lectures = models.FloatField(null=True, blank=True)
    avg_time_spent_lectures = models.FloatField(null=True, blank=True)
    median_time_spent_lectures = models.FloatField(null=True, blank=True)
    q1_time_spent_lectures = models.FloatField(null=True, blank=True)
    q3_time_spent_lectures = models.FloatField(null=True, blank=True)

    # Fields for time_spent_homework
    min_time_spent_homework = models.FloatField(null=True, blank=True)
    max_time_spent_homework = models.FloatField(null=True, blank=True)
    avg_time_spent_homework = models.FloatField(null=True, blank=True)
    median_time_spent_homework = models.FloatField(null=True, blank=True)
    q1_time_spent_homework = models.FloatField(null=True, blank=True)
    q3_time_spent_homework = models.FloatField(null=True, blank=True)

    last_calculated = models.DateTimeField(auto_now=True)

    def get_value(self, field_name, stats_type):
        attribute_name = f"{stats_type}_{field_name}"
        return getattr(self, attribute_name)

    def get_stat_fields(self):
        sections = display.homework_stat_sections()
        return display.build_stat_fields(self, sections)

    def __str__(self):
        return f"Statistics for {self.homework.slug}"
