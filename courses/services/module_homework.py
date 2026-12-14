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

import logging
import posixpath
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from community_base.homework_steps.models import HomeworkDraft
from community_base.homework_steps.services import DraftConflict
from community_base.homework_steps.types import (
    Assignment,
    Option,
)
from community_base.homework_steps.types import (
    Question as StepQuestion,
)
from community_base.jobs.dispatch import _best_effort_submit, hash_key, hash_payload
from community_base.jobs.models import JobIntent
from community_base.jobs.registry import get_handler, validate_payload
from community_base.kernel.context import current_context
from django.core.cache import cache
from django.db import connections, transaction
from django.db.models import BigIntegerField, Case, Exists, Field, Func, Q, Subquery, Value, When
from django.db.models.constants import OnConflict
from django.db.models.functions import Coalesce, JSONObject
from django.db.models.sql import InsertQuery
from django.urls import reverse
from django.utils import timezone

from core.shared_public_cache import CONTENT_VALUE_TTL_SECONDS, shared_public_value
from course_management.mail_payloads import normalized_user_email
from courses.models import (
    Cohort,
    CohortSharedModule,
    Course,
    DeliveryMode,
    SharedModule,
)
from courses.models.cohort import CourseRegistration, Enrollment
from courses.models.homework import (
    Answer,
    AnswerTypes,
    Homework,
    HomeworkState,
    Question,
    QuestionTypes,
    Submission,
)
from courses.models.project import ProjectSubmission
from courses.services.course_rail import rail_placement
from courses.services.launch_validation import serialize_rows
from courses.services.learner_state import _LEARNER_STAMP_TIMEOUT, _user_stamp_key
from courses.services.member_home_cache import forget_member_home
from courses.views.homework_confirmation import (
    HOMEWORK_CONFIRMATION_HANDLER,
    HOMEWORK_CONFIRMATION_MAX_ATTEMPTS,
    homework_confirmation_idempotency_key,
)
from courses.views.homework_steps import assignment_key, option_key, question_key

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
    # One flat shape under /courses/ (see courses.urls
    # "shared_module_homework"); slugs never need quoting, so callers that
    # draw it on every render skip the resolver round trip.
    return f"/courses/{course.slug}/{module.slug}/homework"


def module_homework_step_path(course: Course, module: SharedModule, step: str) -> str:
    return reverse(
        "shared_module_homework_step",
        kwargs={"course_slug": course.slug, "module_slug": module.slug, "homework_step": step},
    )


@dataclass(frozen=True)
class ReaderEnrollments:
    """The signed-in reader's enrollments in one course family."""

    by_cohort: dict[int, Any] = field(default_factory=dict)

    @property
    def self_paced(self) -> bool:
        return any(
            enrollment.course.delivery_mode == DeliveryMode.SELF_PACED
            for enrollment in self.by_cohort.values()
        )


def reader_enrollments(user, course: Course) -> ReaderEnrollments:
    if not getattr(user, "is_authenticated", False):
        return ReaderEnrollments()
    # The request-memoized snapshot of every enrollment the reader holds: the
    # self-paced practice notice reads the same rows, so a practice page pays
    # for them once (intake 2a615bbd).
    from courses.services.learner_state import learner_enrollments, learner_value_active

    rows: list[Any] = []
    if learner_value_active():
        rows = [row for row in learner_enrollments(user) if row.family_id == course.pk]
    else:
        from courses.services.viewer_state import viewer_enrollments

        rows = [row for row in viewer_enrollments(user) if row.course.course_id == course.pk]
    return ReaderEnrollments(by_cohort={row.course_id: row for row in rows})


def module_homework_placement(
    course: Course,
    module: SharedModule,
    enrollments: ReaderEnrollments | None = None,
) -> CohortSharedModule | None:
    """The cohort placement whose homework this reader sees for ``module``."""

    if enrollments is not None and enrollments.by_cohort:
        # The reader's own placement only ever comes from a live cohort, and
        # the enrollments already in hand say which those are: a reader with
        # no live enrollment skips this query and takes the rail's placement.
        live_ids = [
            cohort_id
            for cohort_id, enrollment in enrollments.by_cohort.items()
            if enrollment.course.delivery_mode == DeliveryMode.LIVE
        ]
        if live_ids:
            own = (
                CohortSharedModule.objects.filter(
                    shared_module=module,
                    cohort_id__in=live_ids,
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


def module_homework_write_placement(
    module: SharedModule, enrollments: ReaderEnrollments
) -> CohortSharedModule | None:
    # Prefer the same open, enrolled live cohort as the GET, with the newest
    # published placement as the fallback, in one query.
    live_ids = [
        cohort_id
        for cohort_id, enrollment in enrollments.by_cohort.items()
        if enrollment.course.delivery_mode == DeliveryMode.LIVE
    ]
    return (
        CohortSharedModule.objects.filter(
            shared_module=module,
            cohort__visible=True,
            terminal_homework__isnull=False,
        )
        .select_related("cohort", "terminal_homework")
        .order_by(
            Case(
                When(
                    cohort_id__in=live_ids,
                    cohort__delivery_mode=DeliveryMode.LIVE,
                    terminal_homework__state=HomeworkState.OPEN.value,
                    then=Value(0),
                ),
                default=Value(1),
            ),
            "-cohort__year",
            "-cohort__identifier",
        )
        .first()
    )


def answer_mode(
    user,
    cohort: Cohort,
    homework: Homework,
    enrollments: ReaderEnrollments,
    *,
    submission: Any | None,
    wall_blocked: bool,
) -> str:
    """What this reader may do with ``homework`` (see the module docstring)."""

    if not getattr(user, "is_authenticated", False):
        return PUBLIC
    from courses.services.deadline_availability import homework_accepting_submissions

    is_open = homework_accepting_submissions(homework)
    if not is_open and submission is not None:
        return SUBMITTED
    # The one self-paced rule the homework and project pages share
    # (courses.services.self_paced.practice_notice): a reader whose place in
    # the family is self-paced practises instead of submitting.
    self_paced_only = False
    enrolled_here = enrollments.by_cohort.get(cohort.pk) if enrollments is not None else None
    if cohort.delivery_mode == DeliveryMode.LIVE and enrolled_here is not None:
        # practice_notice returns "" for a reader enrolled in the live
        # cohort, but only after reading every registration of the reader:
        # the enrollment already in hand answers it with no query.
        pass
    else:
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
_SUBMIT_RESULTS_HEADING = re.compile(
    r"^(#{1,6})\s+(?:Submit(?:\s+the\s+results|\s+your\s+results)?|Submitting\s+the\s+solutions?)\b",
    re.IGNORECASE,
)

CLOSEST_MATCH_NOTE = (
    "If your answer doesn't match any option exactly, select the closest one. "
    "If it's exactly in between two options, select the higher value."
)


def is_closest_match_question(question: PublicQuestion) -> bool:
    """Whether ``question`` is a numerical choice question where rounding can vary.

    Float/decimal multiple-choice options (e.g. ``21.2``, ``0.369``) can differ
    slightly across library versions or rounding, so they carry the closest-match
    guidance inline.  Exact small integer counts (e.g. ``1, 2, 3, 4``) do not.
    """

    if question.kind != "choice" or len(question.options) < 2:
        return False
    has_decimal = False
    for option in question.options:
        cleaned = option.label.strip().strip("`").replace(",", "").rstrip("%").strip()
        if not cleaned:
            return False
        try:
            float(cleaned)
        except ValueError:
            return False
        if "." in cleaned:
            has_decimal = True
    return has_decimal


def strip_submit_results_section(markdown: str) -> tuple[str, bool]:
    """Remove legacy 'Submit the results' sections from inline homework closing prose.

    Inline homework submits directly on the page, so the old GitHub-only
    'Submit your results here: https://...' block is redundant.  Returns
    ``(cleaned_markdown, had_closest_match_hint)``.
    """

    if not markdown.strip():
        return "", False
    kept: list[str] = []
    stripped: list[str] = []
    skip_level: int | None = None
    fence: str | None = None
    for line in markdown.splitlines(keepends=True):
        fenced = _FENCE.match(line)
        if fenced:
            marker = fenced.group(1)[0]
            fence = None if fence == marker else (fence or marker)
        if fence is None and not fenced:
            submit_heading = _SUBMIT_RESULTS_HEADING.match(line)
            any_heading = _ANY_HEADING.match(line)
            if submit_heading:
                skip_level = len(submit_heading.group(1))
                stripped.append(line)
                continue
            if skip_level is not None and any_heading and len(any_heading.group(1)) <= skip_level:
                skip_level = None
        if skip_level is not None:
            stripped.append(line)
        else:
            kept.append(line)
    stripped_text = "".join(stripped).casefold()
    had_closest_hint = "closest" in stripped_text and (
        "match" in stripped_text or "between" in stripped_text or "option" in stripped_text
    )
    return "".join(kept).strip(), had_closest_hint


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
    #: Guidance shown on the intro step when numerical options may need closest-match selection.
    closest_match_note: str = ""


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


_MARKDOWN_LINK_RE = re.compile(r"(?<!\!)\[([^\]]*)\]\(([^)\n]+)\)")
_FENCED_CODE_RE = re.compile(r"(?ms)^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?^[ \t]*\1[ \t]*(?:\n|$)")


def homework_github_url(homework: Homework) -> str:
    """The GitHub blob URL for ``homework``'s authored instructions, or ``''``."""

    if homework.instructions_url:
        return homework.instructions_url
    source_path = homework.instructions_source_path or ""
    course = getattr(homework.course, "course", None)
    repo_url = getattr(course, "github_repo_url", "") if course is not None else ""
    if not source_path or not repo_url:
        return ""
    from courses.services.lesson_content import canonical_github_source_url

    return canonical_github_source_url(
        repository_url=repo_url,
        commit_sha=homework.source_commit_sha or "main",
        source_path=source_path,
    )


def _rewrite_homework_markdown_links(homework: Homework, markdown: str) -> str:
    """Rewrite repo-relative Markdown links in homework instructions.

    Links to published shared lessons and modules become canonical site URLs;
    other repo-relative files (such as notebooks or code) become GitHub blob
    URLs so every authored resource works from the homework page.
    """

    source_path = homework.instructions_source_path or ""
    if not markdown or not source_path:
        return markdown

    from courses.models import SharedLesson
    from courses.services.lesson_content import canonical_github_source_url

    course = getattr(homework.course, "course", None)
    public_urls: dict[str, str] = {}
    repo_url = ""
    if course is not None:
        repo_url = getattr(course, "github_repo_url", "") or ""
        modules = SharedModule.objects.filter(
            curriculum__course=course,
            published=True,
            retired_at__isnull=True,
        ).only("id", "slug", "source_path")
        for mod in modules:
            mod_url = reverse("shared_module", args=[course.slug, mod.slug])
            if mod.source_path:
                public_urls[mod.source_path] = mod_url
                parent = str(PurePosixPath(mod.source_path).parent)
                if parent and parent != ".":
                    public_urls[f"{parent}/README.md"] = mod_url
        lessons = (
            SharedLesson.objects.filter(
                module__curriculum__course=course,
                module__published=True,
                module__retired_at__isnull=True,
                published=True,
                retired_at__isnull=True,
            )
            .select_related("module")
            .only("slug", "source_path", "module__slug")
        )
        for lesson in lessons:
            if lesson.source_path:
                public_urls[lesson.source_path] = reverse(
                    "shared_lesson", args=[course.slug, lesson.module.slug, lesson.slug]
                )

    if not repo_url and homework.instructions_url:
        parsed_instr = urlsplit(homework.instructions_url)
        parts = [part for part in parsed_instr.path.split("/") if part]
        if len(parts) >= 2 and parsed_instr.netloc.lower() == "github.com":
            repo_url = f"https://github.com/{parts[0]}/{parts[1]}"

    commit_ref = homework.source_commit_sha or "main"
    fenced_ranges = tuple(
        (match.start(), match.end()) for match in _FENCED_CODE_RE.finditer(markdown)
    )

    def replace(match: re.Match[str]) -> str:
        if any(start <= match.start() < end for start, end in fenced_ranges):
            return match.group(0)
        target = match.group(2).strip()
        if target.startswith("<") and ">" in target:
            target_value, suffix = target[1:].split(">", 1)
            suffix = ">" + suffix
        else:
            target_value, separator, title = target.partition(" ")
            suffix = f"{separator}{title}" if separator else ""
        parsed = urlsplit(target_value)
        if parsed.scheme or parsed.netloc or not parsed.path or parsed.path.startswith("/"):
            return match.group(0)
        resolved = posixpath.normpath(str(PurePosixPath(source_path).parent / parsed.path))
        if resolved == "." or resolved.startswith("../"):
            return match.group(0)
        public_url = public_urls.get(resolved)
        if public_url is not None:
            rewritten = urlunsplit(("", "", public_url, parsed.query, parsed.fragment))
            return f"[{match.group(1)}]({rewritten}{suffix})"
        if repo_url:
            gh_url = canonical_github_source_url(
                repository_url=repo_url,
                commit_sha=commit_ref,
                source_path=resolved,
            )
            if parsed.fragment:
                gh_url = f"{gh_url}#{parsed.fragment}"
            return f"[{match.group(1)}]({gh_url}{suffix})"
        return match.group(0)

    return _MARKDOWN_LINK_RE.sub(replace, markdown)


def homework_sections(
    homework: Homework, questions: list[PublicQuestion] | None = None
) -> HomeworkSections:
    """The rendered, question-bound instructions of ``homework`` (public; cached).

    ``questions`` reuses the public questions the caller already holds, so a
    render that drew the rows does not re-read them from the shared cache.
    """

    from courses.registration import render_markdown

    homework_id = homework.pk
    markdown = homework.instructions_markdown or ""

    def build() -> HomeworkSections:
        bound = questions if questions is not None else public_questions(homework)
        if not markdown.strip():
            return HomeworkSections()
        rewritten = _rewrite_homework_markdown_links(homework, markdown)
        intro, sections, closing = split_question_sections(rewritten)
        if intro:
            first_line, _, rest = intro.partition("\n")
            if (
                first_line.startswith(("# ", "## "))
                and first_line.lstrip("#").strip().casefold() == homework.title.strip().casefold()
            ):
                intro = rest.lstrip("\n")
        numbers = [number for number, _, _ in sections]
        if (
            not sections
            or numbers != list(range(1, len(sections) + 1))
            or len(sections) > len(bound)
        ):
            # Nothing to bind safely: the instructions stay one document.
            cleaned_doc, had_closest_hint = strip_submit_results_section(rewritten)
            note = (
                CLOSEST_MATCH_NOTE
                if had_closest_hint or any(is_closest_match_question(q) for q in bound)
                else ""
            )
            return HomeworkSections(
                intro_html=render_markdown(cleaned_doc) if cleaned_doc else "",
                closest_match_note=note,
            )
        cleaned_closing, had_closest_hint = strip_submit_results_section(closing)
        note = (
            CLOSEST_MATCH_NOTE
            if had_closest_hint or any(is_closest_match_question(q) for q in bound)
            else ""
        )
        prompts: dict[str, str] = {}
        labels: dict[str, str] = {}
        leads: dict[str, str] = {}
        for number, lead, section in sections:
            key = bound[number - 1].key
            heading, _, body = section.partition("\n")
            labels[key] = heading.lstrip("#").strip()
            prompts[key] = render_markdown(body.strip()) if body.strip() else ""
            if lead:
                leads[key] = render_markdown(lead)
        return HomeworkSections(
            intro_html=render_markdown(intro) if intro else "",
            prompts=prompts,
            closing_html=render_markdown(cleaned_closing) if cleaned_closing else "",
            labels=labels,
            leads=leads,
            closest_match_note=note,
        )

    return shared_public_value("embedded-homework-sections-v2", build, parts=(homework_id,))


ENROLLMENT_CONFIRMATION_HANDLER = "courses.homework-enrollment-confirmation"


def _register_enrollment_confirmation() -> None:
    from community_base.jobs.registry import JobContext, JobPayload, register_handler

    @register_handler(ENROLLMENT_CONFIRMATION_HANDLER)
    def confirm_enrollment(context: JobContext, payload: JobPayload) -> None:
        from course_management.package_mail import send_enrollment_confirmation_mail
        from courses.models.cohort import Enrollment

        enrollment_id = payload.get("enrollment_id")
        if type(enrollment_id) is not int:
            raise ValueError("invalid_enrollment_id")
        enrollment = (
            Enrollment.objects.select_related("student", "course__course")
            .filter(pk=enrollment_id)
            .first()
        )
        if enrollment is not None:
            send_enrollment_confirmation_mail(enrollment)


_register_enrollment_confirmation()


logger = logging.getLogger(__name__)


class EnrollmentRace(Exception):
    """Another action enrolled this learner while the submission was being validated."""


@dataclass(frozen=True)
class SubmissionInputs:
    submission: Submission
    is_update: bool
    enrollment: Enrollment
    new_enrollment: bool
    draft: HomeworkDraft | None
    wall_clear: bool
    used_links: set[str]


# Only form-owned columns are replaced on a re-submit. Scoring and the
# enrollment association belong to their respective writers.
_FORM_COLUMNS = (
    "submitted_at",
    "homework_link",
    "learning_in_public_links",
    "time_spent_lectures",
    "time_spent_homework",
    "problems_comments",
    "faq_contribution_url",
)


class PgArraySubquery(Subquery):
    """Collect a single-column subquery into a PostgreSQL array."""

    template = "ARRAY(%(subquery)s)"
    output_field = Field()


class _PgJsonArraySubquery(Subquery):
    """Collect a single-column JSON subquery into a decoded JSON array."""

    template = "array_to_json(ARRAY(%(subquery)s))"
    output_field = Field()


def _next_id(model):
    sequence = Func(Value(model._meta.db_table), Value("id"), function="pg_get_serial_sequence")
    return Func(sequence, function="nextval", output_field=BigIntegerField())


def lock_module_homework(homework_id: int) -> None:
    # The classic writer and deadline transitions serialize on this same row.
    # Read the locked homework and learner inputs in the next statement so its
    # snapshot follows the lock even after waiting for another writer.
    serialize_rows(Homework.objects.filter(pk=homework_id))


def load_module_submission_inputs(
    homework: Homework, user: Any
) -> tuple[Homework | None, SubmissionInputs | None]:
    submissions = Submission.objects.filter(homework_id=homework.pk, student=user).order_by("pk")
    enrollments = Enrollment.objects.filter(course_id=homework.course_id, student=user).order_by(
        "pk"
    )
    drafts = HomeworkDraft.objects.filter(user=user, assignment_key=assignment_key(homework))
    annotations: dict[str, Any] = {
        "_submission": Subquery(
            submissions.annotate(
                payload=JSONObject(
                    id="pk",
                    enrollment_id="enrollment_id",
                    **{name: name for name in _FORM_COLUMNS if name != "submitted_at"},
                )
            ).values("payload")[:1]
        ),
        "_submission_id": Coalesce(
            Subquery(submissions.values("pk")[:1]),
            _next_id(Submission),
            output_field=BigIntegerField(),
        ),
        "_enrollment_id": Coalesce(
            Subquery(enrollments.values("pk")[:1]),
            _next_id(Enrollment),
            output_field=BigIntegerField(),
        ),
        "_lip_disabled": Subquery(enrollments.values("disable_learning_in_public")[:1]),
        "_draft": Subquery(
            drafts.annotate(
                payload=JSONObject(
                    id="pk",
                    token="token",
                    revision="revision",
                    answers="answers",
                    final_fields="final_fields",
                )
            ).values("payload")[:1]
        ),
    }
    needs_approval = homework.course.requires_registration_approval and not user.is_staff
    if needs_approval:
        annotations["_approved"] = Exists(
            CourseRegistration.objects.filter(
                email_normalized=normalized_user_email(user),
                course_id=homework.course_id,
                status=CourseRegistration.Status.APPROVED,
            ).exclude(email_normalized="")
        )
    if homework.learning_in_public_cap:
        other_homeworks = (
            Submission.objects.filter(
                student=user,
                homework__course_id=homework.course_id,
                learning_in_public_links__isnull=False,
            )
            .exclude(pk__in=submissions.values("pk")[:1])
            .order_by()
        )
        other_projects = ProjectSubmission.objects.filter(
            student=user,
            project__course_id=homework.course_id,
            volunteer_review_only=False,
            learning_in_public_links__isnull=False,
        ).order_by()
        annotations["_used_links"] = _PgJsonArraySubquery(
            other_homeworks.values("learning_in_public_links").union(
                other_projects.values("learning_in_public_links"), all=True
            )
        )
    locked = (
        Homework.objects.select_related("course__course")
        .only(
            "slug",
            "title",
            "state",
            "due_date",
            "homework_url_field",
            "time_spent_lectures_field",
            "time_spent_homework_field",
            "learning_in_public_cap",
            "faq_contribution_field",
            "course__slug",
            "course__identifier",
            "course__delivery_mode",
            "course__requires_registration_approval",
            "course__homework_problems_comments_field",
            "course__course__slug",
        )
        .filter(pk=homework.pk)
        .annotate(**annotations)
        .first()
    )
    if locked is None:
        return None, None
    draft_data = getattr(locked, "_draft", None)
    if draft_data is not None:
        from uuid import UUID

        draft_data["token"] = UUID(draft_data["token"])
    draft = (
        HomeworkDraft(user_id=user.pk, assignment_key=assignment_key(locked), **draft_data)
        if draft_data is not None
        else None
    )
    lip_disabled = getattr(locked, "_lip_disabled", None)
    enrollment = Enrollment(
        id=getattr(locked, "_enrollment_id", None),
        student=user,
        course=locked.course,
        disable_learning_in_public=bool(lip_disabled),
    )
    previous = getattr(locked, "_submission", None)
    submission = Submission(
        student=user,
        homework=locked,
        **(
            previous
            if previous is not None
            else {
                "id": getattr(locked, "_submission_id", None),
                "enrollment_id": enrollment.pk,
            }
        ),
    )
    used_links_raw = getattr(locked, "_used_links", None) or ()
    return locked, SubmissionInputs(
        submission=submission,
        is_update=previous is not None,
        enrollment=enrollment,
        new_enrollment=previous is None and lip_disabled is None,
        draft=draft,
        wall_clear=not needs_approval or bool(getattr(locked, "_approved", False)),
        used_links={link for links in used_links_raw for link in (links or ())},
    )


def _insert(model, rows, using, *, conflict=None, update_fields=(), unique_fields=()):
    query = InsertQuery(
        model,
        on_conflict=conflict,
        update_fields=[model._meta.get_field(name) for name in update_fields],
        unique_fields=[model._meta.get_field(name) for name in unique_fields],
    )
    fields = model._meta.concrete_fields
    if rows[0].pk is None:
        fields = [field for field in fields if not field.primary_key]
    query.insert_values(fields, rows)
    ((sql, params),) = query.get_compiler(using=using).as_sql()
    return sql, params


def _intent(handler, key, payload, max_attempts=HOMEWORK_CONFIRMATION_MAX_ATTEMPTS):
    get_handler(handler)
    payload = validate_payload(payload)
    return JobIntent(
        handler=handler,
        key_hash=hash_key(key),
        payload=payload,
        payload_hash=hash_payload(payload),
        max_attempts=max_attempts,
        available_at=timezone.now(),
        correlation_id=current_context().correlation_id or "",
    )


def persist_module_submission(
    inputs: SubmissionInputs,
    answers: list[Answer],
    submitted_draft: tuple[int, int, Any] | None,
    update_url: str,
) -> None:
    """Persist the submission, answers, and mail intents with the draft revision check.

    The caller holds the homework lock and owns the transaction. A lost
    draft revision or an enrollment race rolls back every CTE.
    """
    submission = inputs.submission
    connection = connections[submission._state.db or "default"]
    using = connection.alias
    clauses: list[str] = []
    params: list[Any] = []
    checks = ["(SELECT id FROM saved)"]
    if submitted_draft is not None:
        draft_table = connection.ops.quote_name(HomeworkDraft._meta.db_table)
        clauses.append(
            f"consumed AS (DELETE FROM {draft_table} WHERE id = %s AND revision = %s "
            "AND token = %s RETURNING id)"
        )
        params.extend(submitted_draft)
        checks.append("EXISTS (SELECT 1 FROM consumed)")
    if inputs.new_enrollment:
        sql, values = _insert(Enrollment, [inputs.enrollment], using, conflict=OnConflict.IGNORE)
        clauses.append(f"enrolled AS ({sql} RETURNING id)")
        params.extend(values)
        checks.append("EXISTS (SELECT 1 FROM enrolled)")

    sql, values = _insert(
        Submission,
        [submission],
        using,
        conflict=OnConflict.UPDATE,
        update_fields=_FORM_COLUMNS,
        unique_fields=("id",),
    )
    clauses.append(f"saved AS ({sql} RETURNING id)")
    params.extend(values)
    if answers:
        sql, values = _insert(
            Answer,
            answers,
            using,
            conflict=OnConflict.UPDATE,
            update_fields=("answer_text",),
            unique_fields=("submission", "question"),
        )
        clauses.append(f"answered AS ({sql})")
        params.extend(values)

    if update_url:
        split_url = urlsplit(update_url)
        intents = [
            _intent(
                HOMEWORK_CONFIRMATION_HANDLER,
                homework_confirmation_idempotency_key(submission),
                {
                    "submission_id": submission.pk,
                    "update_scheme": split_url.scheme,
                    "update_netloc": split_url.netloc,
                    "update_path": split_url.path,
                },
            )
        ]
        if inputs.new_enrollment:
            intents.append(
                _intent(
                    ENROLLMENT_CONFIRMATION_HANDLER,
                    f"homework-enrollment:{inputs.enrollment.pk}",
                    {"enrollment_id": inputs.enrollment.pk},
                )
            )
        sql, values = _insert(JobIntent, intents, using, conflict=OnConflict.IGNORE)
        clauses.append(f"queued AS ({sql} RETURNING id)")
        params.extend(values)
        checks.append("ARRAY(SELECT id FROM queued)")

    with connection.cursor() as cursor:
        cursor.execute(f"WITH {', '.join(clauses)} SELECT {', '.join(checks)}", params)
        _, *results = cursor.fetchone()
    if submitted_draft is not None and not results.pop(0):
        raise DraftConflict
    if inputs.new_enrollment and not results.pop(0):
        raise EnrollmentRace
    job_ids = results[0] if results else []

    def after_commit() -> None:
        # These bulk writes bypass model signals. Invalidate once after
        # commit, so readers cannot refill the caches from pre-commit rows.
        try:
            from courses.views.course_leaderboard_breakdown import _enrollment_version_key

            stamp = uuid4().hex
            stamps = {_user_stamp_key(submission.student_id): stamp}
            if submission.enrollment_id:
                stamps[_enrollment_version_key(submission.enrollment_id)] = stamp
            cache.set_many(stamps, _LEARNER_STAMP_TIMEOUT)
            forget_member_home(submission.student_id)
        except Exception:
            logger.warning("homework submission cache invalidation failed", exc_info=True)
        for job_id in job_ids:
            _best_effort_submit(job_id)

    transaction.on_commit(after_commit, using=using, robust=True)


@dataclass(frozen=True)
class CohortSubmissionInputs:
    submission: Submission
    is_update: bool
    enrollment: Enrollment
    new_enrollment: bool
    wall_clear: bool
    is_self_paced_practice: bool
    used_links: set[str]


def load_cohort_submission_inputs_for_update(
    homework: Homework,
    user: Any,
    *,
    family_runs_self_paced: bool = False,
    check_used_links: bool = False,
) -> tuple[Homework | None, CohortSubmissionInputs | None]:
    """Load fresh homework and all cohort-submit learner inputs in one primary query."""

    submissions = Submission.objects.filter(homework_id=homework.pk, student=user).order_by("pk")
    enrollments = Enrollment.objects.filter(course_id=homework.course_id, student=user).order_by(
        "pk"
    )
    annotations: dict[str, Any] = {
        "_submission": Subquery(
            submissions.annotate(
                payload=JSONObject(
                    id="pk",
                    enrollment_id="enrollment_id",
                    **{name: name for name in _FORM_COLUMNS if name != "submitted_at"},
                )
            ).values("payload")[:1]
        ),
        "_submission_id": Coalesce(
            Subquery(submissions.values("pk")[:1]),
            _next_id(Submission),
            output_field=BigIntegerField(),
        ),
        "_enrollment_id": Coalesce(
            Subquery(enrollments.values("pk")[:1]),
            _next_id(Enrollment),
            output_field=BigIntegerField(),
        ),
        "_lip_disabled": Subquery(enrollments.values("disable_learning_in_public")[:1]),
    }
    email = normalized_user_email(user)
    needs_approval = homework.course.requires_registration_approval and not user.is_staff
    if needs_approval:
        annotations["_approved"] = Exists(
            CourseRegistration.objects.filter(
                email_normalized=email,
                course_id=homework.course_id,
                status=CourseRegistration.Status.APPROVED,
            ).exclude(email_normalized="")
        )
    check_self_paced = (
        family_runs_self_paced
        and homework.course.delivery_mode != DeliveryMode.SELF_PACED
        and not user.is_staff
    )
    if check_self_paced:
        reg_filter = Q(user=user) | Q(email_normalized=email) if email else Q(user=user)
        annotations["_has_cohort_reg"] = Exists(
            CourseRegistration.objects.filter(reg_filter, course_id=homework.course_id)
        )
        annotations["_has_self_paced_enr"] = Exists(
            Enrollment.objects.filter(
                student=user,
                course__course_id=homework.course.course_id,
                course__delivery_mode=DeliveryMode.SELF_PACED,
            )
        )
    if check_used_links and homework.learning_in_public_cap:
        other_homeworks = (
            Submission.objects.filter(
                student=user,
                homework__course_id=homework.course_id,
                learning_in_public_links__isnull=False,
            )
            .exclude(pk__in=submissions.values("pk")[:1])
            .order_by()
        )
        other_projects = ProjectSubmission.objects.filter(
            student=user,
            project__course_id=homework.course_id,
            volunteer_review_only=False,
            learning_in_public_links__isnull=False,
        ).order_by()
        annotations["_used_links"] = _PgJsonArraySubquery(
            other_homeworks.values("learning_in_public_links").union(
                other_projects.values("learning_in_public_links"), all=True
            )
        )
    locked = (
        Homework.objects.select_related("course__course")
        .only(
            "slug",
            "title",
            "state",
            "due_date",
            "homework_url_field",
            "time_spent_lectures_field",
            "time_spent_homework_field",
            "learning_in_public_cap",
            "faq_contribution_field",
            "course__slug",
            "course__identifier",
            "course__delivery_mode",
            "course__requires_registration_approval",
            "course__homework_problems_comments_field",
            "course__course_id",
            "course__course__slug",
        )
        .filter(pk=homework.pk)
        .annotate(**annotations)
        .first()
    )
    if locked is None:
        return None, None
    lip_disabled = getattr(locked, "_lip_disabled", None)
    enrollment = Enrollment(
        id=getattr(locked, "_enrollment_id", None),
        student=user,
        course=locked.course,
        disable_learning_in_public=bool(lip_disabled),
    )
    previous = getattr(locked, "_submission", None)
    submission = Submission(
        student=user,
        homework=locked,
        **(
            previous
            if previous is not None
            else {
                "id": getattr(locked, "_submission_id", None),
                "enrollment_id": enrollment.pk,
            }
        ),
    )
    submission.submitted_at = timezone.now()
    used_links_raw = getattr(locked, "_used_links", None) or ()
    is_self_paced_practice = bool(
        check_self_paced
        and lip_disabled is None
        and not getattr(locked, "_has_cohort_reg", False)
        and getattr(locked, "_has_self_paced_enr", False)
    )
    return locked, CohortSubmissionInputs(
        submission=submission,
        is_update=previous is not None,
        enrollment=enrollment,
        new_enrollment=previous is None and lip_disabled is None,
        wall_clear=not needs_approval or bool(getattr(locked, "_approved", False)),
        is_self_paced_practice=is_self_paced_practice,
        used_links={link for links in used_links_raw for link in (links or ())},
    )


def persist_cohort_submission(
    inputs: CohortSubmissionInputs,
    answers: list[Answer],
    *,
    draft_key: str,
    update_url: str,
) -> None:
    """Persist cohort homework submission, answers, draft clear, and mail intents in one CTE."""

    submission = inputs.submission
    connection = connections[submission._state.db or "default"]
    using = connection.alias
    hw = submission.homework
    hw_table = connection.ops.quote_name(Homework._meta.db_table)
    clauses: list[str] = [
        f"locked AS (UPDATE {hw_table} SET id = id WHERE id = %s AND state = %s "
        "AND due_date = %s RETURNING id)"
    ]
    params: list[Any] = [hw.pk, hw.state, hw.due_date]
    checks = ["(SELECT id FROM saved)", "EXISTS (SELECT 1 FROM locked)"]
    if inputs.new_enrollment:
        sql, values = _insert(Enrollment, [inputs.enrollment], using, conflict=OnConflict.IGNORE)
        clauses.append(f"enrolled AS ({sql} RETURNING id)")
        params.extend(values)
        checks.append("EXISTS (SELECT 1 FROM enrolled)")

    sql, values = _insert(
        Submission,
        [submission],
        using,
        conflict=OnConflict.UPDATE,
        update_fields=_FORM_COLUMNS,
        unique_fields=("id",),
    )
    clauses.append(f"saved AS ({sql} RETURNING id)")
    params.extend(values)
    if answers:
        sql, values = _insert(
            Answer,
            answers,
            using,
            conflict=OnConflict.UPDATE,
            update_fields=("answer_text",),
            unique_fields=("submission", "question"),
        )
        clauses.append(f"answered AS ({sql})")
        params.extend(values)

    draft_table = connection.ops.quote_name(HomeworkDraft._meta.db_table)
    clauses.append(
        f"cleared AS (DELETE FROM {draft_table} WHERE user_id = %s AND assignment_key = %s)"
    )
    params.extend([submission.student_id, draft_key])

    if update_url:
        split_url = urlsplit(update_url)
        intents = [
            _intent(
                HOMEWORK_CONFIRMATION_HANDLER,
                homework_confirmation_idempotency_key(submission),
                {
                    "submission_id": submission.pk,
                    "update_scheme": split_url.scheme,
                    "update_netloc": split_url.netloc,
                    "update_path": split_url.path,
                },
            )
        ]
        if inputs.new_enrollment:
            intents.append(
                _intent(
                    ENROLLMENT_CONFIRMATION_HANDLER,
                    f"homework-enrollment:{inputs.enrollment.pk}",
                    {"enrollment_id": inputs.enrollment.pk},
                )
            )
        sql, values = _insert(JobIntent, intents, using, conflict=OnConflict.IGNORE)
        clauses.append(f"queued AS ({sql} RETURNING id)")
        params.extend(values)
        checks.append("ARRAY(SELECT id FROM queued)")

    with connection.cursor() as cursor:
        cursor.execute(f"WITH {', '.join(clauses)} SELECT {', '.join(checks)}", params)
        _, *results = cursor.fetchone()
    if not results.pop(0):
        raise EnrollmentRace
    if inputs.new_enrollment and not results.pop(0):
        raise EnrollmentRace
    job_ids = results[0] if results else []

    def after_commit() -> None:
        try:
            from courses.views.course_leaderboard_breakdown import _enrollment_version_key

            stamp = uuid4().hex
            stamps = {_user_stamp_key(submission.student_id): stamp}
            if submission.enrollment_id:
                stamps[_enrollment_version_key(submission.enrollment_id)] = stamp
            cache.set_many(stamps, _LEARNER_STAMP_TIMEOUT)
            forget_member_home(submission.student_id)
        except Exception:
            logger.warning("homework submission cache invalidation failed", exc_info=True)
        for job_id in job_ids:
            _best_effort_submit(job_id)

    transaction.on_commit(after_commit, using=using, robust=True)
