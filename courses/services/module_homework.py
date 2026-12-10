"""Homework questions embedded in the cohort-free course content.

Every shared course serves each shared module's homework at
``/courses/<course>/<module>/homework`` and, for a question the course
repository anchors to a lesson (``Question.lesson``), on that lesson page too:
the homework as course content.  ``Course.embedded_homework`` decides only
whether a running cohort's open homework is answered and submitted there
(``courses.views.module_homework``).  The question text stays on its one
cohort-owned ``Question`` row: this module only decides *which* cohort's
homework a reader sees and *what* they may do with it.

Which homework (:func:`module_homework_placement`):

1. a signed-in reader's own live cohort, while its homework for the module is
   open -- their deadline, their submission;
2. otherwise the newest visible cohort that sets homework for the module
   (the course rail's rule), so a new cohort's import switches every
   cohort-free page over to it with no other step.

What the reader may do (:func:`answer_mode`):

* ``public`` -- not signed in: question text and options only;
* ``live`` -- open homework of a live cohort: inline answers autosave to the
  learner's draft and one review-and-submit creates the ``Submission``;
* ``blocked`` -- as ``live``, but the cohort's registration approval is
  pending: questions only, with the approval notice;
* ``submitted`` -- the homework closed with the learner's submission on
  record: their answers, read-only (results once scored);
* ``practice`` -- anything else signed in (a self-paced learner, no live
  cohort, a closed homework they never submitted): answers save to a
  per-module practice draft, never a ``Submission`` and never a score.
  Questions can repeat between cohorts, so practice never checks an answer
  against any cohort's key.

The anonymous serializer (:func:`public_questions`) never loads
``correct_answer`` or ``answer_envelope``, so nothing it returns -- and no
cached public page built from it -- can carry an answer key.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from community_base.homework_steps.types import (
    Assignment,
    Option,
)
from community_base.homework_steps.types import (
    Question as StepQuestion,
)
from django.urls import reverse
from django.utils import timezone

from core.shared_public_cache import CONTENT_VALUE_TTL_SECONDS, shared_public_value
from courses.models import (
    Cohort,
    CohortSharedModule,
    Course,
    DeliveryMode,
    Enrollment,
    SharedModule,
)
from courses.models.homework import (
    AnswerTypes,
    Homework,
    HomeworkState,
    Question,
    QuestionTypes,
    Submission,
)
from courses.services.course_rail import rail_placement
from courses.views.homework_steps import option_key, question_key

PUBLIC = "public"
LIVE = "live"
BLOCKED = "blocked"
SUBMITTED = "submitted"
PRACTICE = "practice"

#: The only ``Question`` columns the public serializer reads.  The answer key
#: (``correct_answer``, ``answer_envelope``) is deliberately absent.
PUBLIC_QUESTION_FIELDS = (
    "id",
    "homework_id",
    "text",
    "question_type",
    "answer_type",
    "possible_answers",
    "source_question_id",
    "source_option_ids",
    "scores_for_correct_answer",
    "lesson_id",
)

_STEP_TYPES = {
    QuestionTypes.MULTIPLE_CHOICE.value: "choice",
    QuestionTypes.CHECKBOXES.value: "checkbox",
    QuestionTypes.FREE_FORM.value: "short_text",
    QuestionTypes.FREE_FORM_LONG.value: "long_text",
}


@dataclass(frozen=True)
class PublicOption:
    key: str
    label: str
    index: int


@dataclass(frozen=True)
class PublicQuestion:
    """One question as anyone may see it: text, options, points -- no answer."""

    pk: int
    key: str
    number: int
    text: str
    kind: str
    options: tuple[PublicOption, ...]
    points: int
    lesson_id: int | None
    #: ``number`` / ``text`` for a short free-form answer's input.
    input_type: str = "text"
    input_step: str = ""

    def step_question(self) -> StepQuestion:
        return StepQuestion(
            key=self.key,
            prompt=self.text,
            type=self.kind,  # type: ignore[arg-type]
            options=tuple(Option(option.key, option.label) for option in self.options),
        )


def serialize_public_question(question: Question, number: int) -> PublicQuestion:
    """The anonymous view of one question; never reads its answer key."""

    labels = question.get_possible_answers()
    options = tuple(
        PublicOption(key=option_key(question, index), label=label, index=index)
        for index, label in enumerate(labels, start=1)
    )
    input_type, input_step = "text", ""
    if question.answer_type == AnswerTypes.INTEGER.value:
        input_type, input_step = "number", "1"
    elif question.answer_type == AnswerTypes.FLOAT.value:
        input_type, input_step = "number", "any"
    return PublicQuestion(
        pk=question.pk,
        key=question_key(question),
        number=number,
        text=question.text,
        kind=_STEP_TYPES[question.question_type],
        options=options,
        points=question.scores_for_correct_answer,
        lesson_id=question.lesson_id,
        input_type=input_type,
        input_step=input_step,
    )


def public_questions(homework: Homework) -> list[PublicQuestion]:
    """Every question of ``homework`` in order, as anyone may see it."""

    homework_id = homework.pk

    def build() -> list[PublicQuestion]:
        rows = Question.objects.filter(homework_id=homework_id).only(*PUBLIC_QUESTION_FIELDS)
        return [
            serialize_public_question(question, number)
            for number, question in enumerate(rows.order_by("id"), start=1)
        ]

    return shared_public_value(
        "embedded-homework-questions", build, parts=(homework_id,), ttl=CONTENT_VALUE_TTL_SECONDS
    )


def embedded_homework_enabled(course: Course) -> bool:
    return bool(getattr(course, "embedded_homework", False))


def module_homework_path(course: Course, module: SharedModule) -> str:
    return reverse(
        "shared_module_homework",
        kwargs={"course_slug": course.slug, "module_slug": module.slug},
    )


@dataclass(frozen=True)
class ReaderEnrollments:
    """The signed-in reader's enrollments in one course family."""

    by_cohort: dict[int, Enrollment] = field(default_factory=dict)

    @property
    def self_paced(self) -> bool:
        return any(
            enrollment.course.delivery_mode == DeliveryMode.SELF_PACED
            for enrollment in self.by_cohort.values()
        )


def reader_enrollments(user, course: Course) -> ReaderEnrollments:
    if not getattr(user, "is_authenticated", False):
        return ReaderEnrollments()
    rows = Enrollment.objects.filter(student=user, course__course=course).select_related("course")
    return ReaderEnrollments(by_cohort={row.course_id: row for row in rows})


def module_homework_placement(
    course: Course,
    module: SharedModule,
    enrollments: ReaderEnrollments | None = None,
) -> CohortSharedModule | None:
    """The cohort placement whose homework this reader sees for ``module``."""

    if enrollments is not None and enrollments.by_cohort:
        own = (
            CohortSharedModule.objects.filter(
                shared_module=module,
                cohort_id__in=list(enrollments.by_cohort),
                cohort__visible=True,
                cohort__delivery_mode=DeliveryMode.LIVE,
                terminal_homework__state=HomeworkState.OPEN.value,
            )
            .select_related("cohort", "terminal_homework")
            .order_by("-cohort__year", "-cohort__identifier")
            .first()
        )
        if own is not None:
            return own
    placement = rail_placement(course, module, None)
    if placement is None or placement.terminal_homework_id is None:
        return None
    return placement


def answer_mode(
    user,
    cohort: Cohort,
    homework: Homework,
    enrollments: ReaderEnrollments,
    *,
    submission: Submission | None,
    wall_blocked: bool,
) -> str:
    """What this reader may do with ``homework`` (see the module docstring)."""

    if not getattr(user, "is_authenticated", False):
        return PUBLIC
    is_open = homework.state == HomeworkState.OPEN.value
    if not is_open and submission is not None:
        return SUBMITTED
    # The one self-paced rule the homework and project pages share
    # (courses.services.self_paced.practice_notice): a reader whose place in
    # the family is self-paced practises instead of submitting.
    from courses.services.self_paced import practice_notice

    self_paced_only = bool(practice_notice(user, cohort))
    if is_open and cohort.delivery_mode == DeliveryMode.LIVE and not self_paced_only:
        return BLOCKED if wall_blocked else LIVE
    return PRACTICE


def practice_assignment(module: SharedModule, questions: list[PublicQuestion]) -> Assignment:
    """The ungraded practice draft for one module: answers only, no final fields.

    Keyed by the module, not a cohort's homework, so a rollover to the next
    cohort's questions keeps whatever still matches by question key.
    """

    return Assignment(
        key=f"dtc:practice:module:{module.pk}",
        title=module.title,
        questions=tuple(question.step_question() for question in questions),
        availability="open",
    )


def next_cohort_start(course: Course):
    """The announced start date of the next live cohort, or ``None``."""

    today = timezone.localdate()
    cohort = (
        Cohort.objects.filter(
            course=course,
            visible=True,
            delivery_mode=DeliveryMode.LIVE,
            start_date__gt=today,
        )
        .order_by("start_date")
        .only("start_date")
        .first()
    )
    return cohort.start_date if cohort is not None else None


def archive_placement(module: SharedModule) -> CohortSharedModule | None:
    """The newest cohort's scored homework for ``module``: the answers archive."""

    return (
        CohortSharedModule.objects.filter(
            shared_module=module,
            cohort__visible=True,
            terminal_homework__state=HomeworkState.SCORED.value,
        )
        .select_related("cohort", "terminal_homework")
        .order_by("-cohort__year", "-cohort__identifier")
        .first()
    )


#: "## Question 2", "### Question 2: Training", "## Question 2 — target size",
#: "## Q2. Records count": the authored question headings the course
#: repositories use.
_QUESTION_HEADING = re.compile(r"^(#{2,3})\s+(?:Question\s+|Q)(\d+)\b", re.IGNORECASE)
_ANY_HEADING = re.compile(r"^(#{1,6})\s+")
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")


@dataclass(frozen=True)
class HomeworkSections:
    """A homework's instructions split around its ``Question N`` sections.

    ``prompts`` binds section N to the homework's N-th question (by key), so
    the authored prompt is drawn once, with that question's answer right
    below it, instead of once in the instructions and again beside the inputs.
    ``leads`` is the text between the previous question and this one ("Getting
    the data"), drawn just before it so the document keeps its authored order.
    """

    intro_html: str = ""
    prompts: dict[str, str] = field(default_factory=dict)
    closing_html: str = ""
    #: Each bound section's own heading ("Question 2: Training the model"),
    #: which becomes the question's label instead of being drawn twice.
    labels: dict[str, str] = field(default_factory=dict)
    leads: dict[str, str] = field(default_factory=dict)


def split_question_sections(markdown: str) -> tuple[str, list[tuple[int, str, str]], str]:
    """``(intro, [(number, lead, section)], closing)`` of one instructions document.

    A section runs from its question heading to the next heading at the same
    or a higher level.  Text after a section that is not itself a question
    (another ``##`` part) is the next question's ``lead``, or the closing
    after the last question.  Heading-shaped lines inside a fenced code block
    never split anything.
    """

    intro: list[str] = []
    pending: list[str] = []
    sections: list[tuple[int, list[str], list[str]]] = []
    target = intro
    level = 0
    fence: str | None = None
    for line in markdown.splitlines(keepends=True):
        fenced = _FENCE.match(line)
        if fenced:
            marker = fenced.group(1)[0]
            fence = None if fence == marker else (fence or marker)
        if fence is None and not fenced:
            question = _QUESTION_HEADING.match(line)
            heading = _ANY_HEADING.match(line)
            if question:
                level = len(question.group(1))
                sections.append((int(question.group(2)), pending, [line]))
                pending = []
                target = sections[-1][2]
                continue
            if heading and sections and target is not pending and len(heading.group(1)) <= level:
                target = pending
        target.append(line)
    return (
        "".join(intro).strip(),
        [
            (number, "".join(lead).strip(), "".join(lines).strip())
            for number, lead, lines in sections
        ],
        "".join(pending).strip(),
    )


def homework_sections(homework: Homework) -> HomeworkSections:
    """The rendered, question-bound instructions of ``homework`` (public; cached)."""

    from courses.registration import render_markdown

    homework_id = homework.pk
    markdown = homework.instructions_markdown or ""

    def build() -> HomeworkSections:
        if not markdown.strip():
            return HomeworkSections()
        intro, sections, closing = split_question_sections(markdown)
        questions = public_questions(homework)
        numbers = [number for number, _, _ in sections]
        if (
            not sections
            or numbers != list(range(1, len(sections) + 1))
            or len(sections) > len(questions)
        ):
            # Nothing to bind safely: the instructions stay one document.
            return HomeworkSections(intro_html=render_markdown(markdown))
        prompts: dict[str, str] = {}
        labels: dict[str, str] = {}
        leads: dict[str, str] = {}
        for number, lead, section in sections:
            key = questions[number - 1].key
            heading, _, body = section.partition("\n")
            labels[key] = heading.lstrip("#").strip()
            prompts[key] = render_markdown(body.strip()) if body.strip() else ""
            if lead:
                leads[key] = render_markdown(lead)
        return HomeworkSections(
            intro_html=render_markdown(intro) if intro else "",
            prompts=prompts,
            closing_html=render_markdown(closing) if closing else "",
            labels=labels,
            leads=leads,
        )

    return shared_public_value("embedded-homework-sections", build, parts=(homework_id,))
