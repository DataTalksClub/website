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

1. a signed-in reader's own live cohort, while its homework is open or the
   cohort has started and the homework deadline is still ahead;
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

import json
import logging
import pickle
import posixpath
import re
from collections.abc import Callable, Hashable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from time import monotonic as _monotonic
from time import time as _wall_clock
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
from community_base.jobs.dispatch import _best_effort_submit
from community_base.jobs.models import JobIntent
from community_base.jobs.registry import get_handler, validate_payload
from community_base.kernel.context import current_context
from django.core.cache import caches
from django.db import connections, transaction
from django.db.models import BigIntegerField, Case, Exists, Field, Func, Q, Subquery, Value, When
from django.db.models.functions import Coalesce, JSONObject
from django.urls import reverse
from django.utils import timezone

from core import db_router, ttl_cache
from core.db_router import _LSN_RE, _committed_lsn, _wrote_in_request, request_has_written
from core.shared_public_cache import CONTENT_VALUE_TTL_SECONDS, shared_public_value
from core.ttl_cache import TieredTTLCache
from course_management.mail_payloads import normalized_user_email
from course_management.package_mail import mail_idempotency_key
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
    Homework,
    HomeworkState,
    Question,
    QuestionTypes,
    Submission,
)
from courses.models.project import Project, ProjectSubmission
from courses.random_names import generate_random_name
from courses.services.course_rail import rail_placement
from courses.services.launch_validation import serialize_rows
from courses.services.learner_state import (
    _LEARNER_STAMP_TIMEOUT,
    LEARNER_STATE_TTL_SECONDS,
    _user_stamp_key,
)
from courses.services.member_home_cache import (
    is_request_created_user,
    member_home_key,
)
from courses.views.homework_confirmation import (
    HOMEWORK_CONFIRMATION_HANDLER,
    HOMEWORK_CONFIRMATION_MAX_ATTEMPTS,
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
    return PublicQuestion(
        pk=question.pk,
        key=question_key(question),
        number=number,
        text=question.text,
        kind=_STEP_TYPES[question.question_type],
        options=options,
        points=question.scores_for_correct_answer,
        lesson_id=question.lesson_id,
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
                )
                .filter(
                    Q(terminal_homework__state=HomeworkState.OPEN.value)
                    | _started_homework_before_deadline()
                )
                .select_related("cohort", "terminal_homework")
                .order_by(
                    Case(
                        When(terminal_homework__state=HomeworkState.OPEN.value, then=Value(0)),
                        default=Value(1),
                    ),
                    "-cohort__year",
                    "-cohort__identifier",
                )
                .first()
            )
            if own is not None:
                return own
    placement = rail_placement(course, module, None)
    if placement is None or placement.terminal_homework_id is None:
        return None
    return placement


def _started_homework_before_deadline() -> Q:
    return Q(
        cohort__finished=False,
        cohort__start_date__lte=timezone.localdate(),
        terminal_homework__due_date__gt=timezone.now(),
    )


def select_homework_placement(
    placements: Sequence[CohortSharedModule], live_ids: set[int]
) -> CohortSharedModule:
    """Prefer the learner's open homework, then their running cohort's homework."""
    own = [
        p
        for p in placements
        if p.cohort_id in live_ids and p.cohort.delivery_mode == DeliveryMode.LIVE
    ]
    now = timezone.now()
    today = timezone.localdate(now)
    for placement in own:
        homework = placement.terminal_homework
        if homework is not None and homework.state == HomeworkState.OPEN.value:
            return placement
    for placement in own:
        homework = placement.terminal_homework
        cohort = placement.cohort
        if (
            homework is not None
            and homework.due_date > now
            and not cohort.finished
            and cohort.start_date is not None
            and cohort.start_date <= today
        ):
            return placement
    return placements[0]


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
                When(
                    _started_homework_before_deadline(),
                    cohort_id__in=live_ids,
                    cohort__delivery_mode=DeliveryMode.LIVE,
                    then=Value(1),
                ),
                default=Value(2),
            ),
            "-cohort__year",
            "-cohort__identifier",
        )
        .first()
    )


def answer_mode(
    cohort: Cohort,
    *,
    accepting: bool,
    submitted: bool,
    self_paced_only: bool,
    wall_blocked: bool,
) -> str:
    """Shared mode for signed-in homework readers and form writes."""
    if not accepting:
        return SUBMITTED if submitted else PRACTICE
    if cohort.delivery_mode != DeliveryMode.LIVE or self_paced_only:
        return PRACTICE
    return BLOCKED if wall_blocked else LIVE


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
    prior_answers: list[Answer]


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
        "_prior_answers": _PgJsonArraySubquery(
            Answer.objects.filter(submission_id=Subquery(submissions.values("pk")[:1]))
            .order_by()
            .annotate(
                payload=JSONObject(
                    question_id="question_id",
                    answer_text="answer_text",
                )
            )
            .values("payload")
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
    prior_answers_raw = getattr(locked, "_prior_answers", None) or ()
    prior_answers = [Answer(**row) for row in prior_answers_raw]
    return locked, SubmissionInputs(
        submission=submission,
        is_update=previous is not None,
        enrollment=enrollment,
        new_enrollment=previous is None and lip_disabled is None,
        draft=draft,
        wall_clear=not needs_approval or bool(getattr(locked, "_approved", False)),
        used_links={link for links in used_links_raw for link in (links or ())},
        prior_answers=prior_answers,
    )


_JOB_KEY_DOMAIN_PREFIX = b"community-base-job-key-v1\x00"


def note_primary_autocommit_lsn(db_conn: Any, raw_lsn: Any) -> None:
    """Record the WAL insert LSN returned by an autocommitted primary write.

    Inside ``RETURNING ..., pg_current_wal_insert_lsn()::text`` of an
    autocommitted data-modifying statement on ``default``, the returned LSN is
    strictly past the prior commit flush and precedes this statement's 40-byte
    commit record, which ``walsender`` flushes in the same atomic commit batch.
    Caching it on ``_committed_lsn`` lets ``ReadReplicaMiddleware`` emit the
    ``_dtc_rw`` pin cookie without an extra ``SELECT pg_current_wal_lsn()``
    WireGuard round trip; any subsequent write in the same request clears
    ``_committed_lsn`` automatically via ``_mark_writes``.
    """

    if db_conn.alias != "default" or db_conn.in_atomic_block:
        return
    if "replica" not in db_router.settings.DATABASES or db_conn.vendor != "postgresql":
        return
    value = str(raw_lsn or "").upper()
    if _LSN_RE.fullmatch(value):
        _committed_lsn.set(value)


_pending_shared_cache_writes: ContextVar[dict[str, tuple[Any, int]] | None] = ContextVar(
    "homework_post_pending_shared_cache_writes", default=None
)


def enqueue_shared_cache_write(entry_key: str, value: Any, ttl_seconds: float) -> None:
    """Buffer a shared metadata fill so the POST's stamp/invalidation write flushes both in 1c."""

    ttl = max(1, int(ttl_seconds))
    pending = _pending_shared_cache_writes.get()
    if pending is not None:
        pending[entry_key] = (value, ttl)
        return
    try:
        caches["default"].set(entry_key, value, ttl)
    except Exception:
        logger.warning("shared homework metadata cache write failed", exc_info=True)


def _pop_pending_shared_cache_writes() -> dict[str, tuple[Any, int]]:
    pending = _pending_shared_cache_writes.get()
    if not pending:
        return {}
    items = dict(pending)
    pending.clear()
    return items


def flush_pending_shared_cache_writes() -> None:
    """Flush any buffered shared metadata writes not already folded into an invalidation write."""

    pending = _pop_pending_shared_cache_writes()
    if not pending:
        return
    try:
        backend: Any = caches["default"]
        if callable(write := getattr(backend, "set_many_pickled", None)):
            write(
                {
                    k: (pickle.dumps(val, pickle.HIGHEST_PROTOCOL), ttl)
                    for k, (val, ttl) in pending.items()
                }
            )
            return
        if len(pending) == 1:
            only_key, (only_val, only_ttl) = next(iter(pending.items()))
            backend.set(only_key, only_val, only_ttl)
        else:
            max_ttl = max(ttl for _, ttl in pending.values())
            backend.set_many({k: val for k, (val, _) in pending.items()}, max_ttl)
    except Exception:
        logger.warning("deferred shared homework metadata flush failed", exc_info=True)


@contextmanager
def coalesce_post_shared_cache_writes() -> Iterator[None]:
    """Coalesce cold shared-cache metadata fills into the POST's cache invalidation round trip."""

    if _pending_shared_cache_writes.get() is not None:
        yield
        return
    token = _pending_shared_cache_writes.set({})
    try:
        yield
    finally:
        try:
            flush_pending_shared_cache_writes()
        finally:
            _pending_shared_cache_writes.reset(token)


@contextmanager
def coalesce_orm_draft_stamp_bump() -> Iterator[None]:
    """Fold ``HomeworkDraft`` ORM signal invalidation into ``bump_user_stamp_fast``."""

    from courses.services import learner_state as ls

    if ls._IN_FLIGHT_INVALIDATION.get() is not None:
        yield
        return
    bucket: tuple[set[int], set[str]] = (set(), set())
    token = ls._IN_FLIGHT_INVALIDATION.set(bucket)
    try:
        yield
    finally:
        ls._IN_FLIGHT_INVALIDATION.reset(token)
        ids, mails = bucket
        if len(ids) == 1 and not mails:
            bump_user_stamp_fast(next(iter(ids)))
        elif ids or mails:
            ls.bump_learner_state(user_ids=ids, emails=mails)


def seed_tiered_cache_local[K: Hashable, V](
    cache: TieredTTLCache[K, V],
    key: K,
    value: V,
) -> None:
    """Warm a ``TieredTTLCache``'s process-local tier in memory without touching Redis."""

    with cache._lock:
        cache._entries[key] = (_monotonic() + cache.ttl_seconds, value)


def store_tiered_cache_value[K: Hashable, V](
    cache: TieredTTLCache[K, V],
    key: K,
    value: V,
    *,
    generation: str,
    entry_key: str,
) -> None:
    """Store ``value`` in ``cache``'s local tier immediately and buffer its shared write."""

    computed_at = _wall_clock()
    _remember_tiered_value(cache, key, value, computed_at, generation)
    enqueue_shared_cache_write(
        entry_key,
        (generation, repr(key), (computed_at, value)),
        cache.shared_ttl_seconds,
    )


def _remember_tiered_value[K: Hashable, V](
    cache: TieredTTLCache[K, V], key: K, value: V, computed_at: float, generation: str
) -> bool:
    expires = computed_at + cache.shared_ttl_seconds
    keep = min(cache.ttl_seconds, expires - _wall_clock())
    if keep <= 0:
        return False
    with cache._lock:
        cache._entries[key] = (_monotonic() + keep, value)
        if isinstance(generation, str) and generation:
            cache._generation_entries[key] = (
                ttl_cache._shared_code_version(),
                generation,
                expires,
                value,
            )
        else:
            cache._generation_entries.pop(key, None)
    return True


def peek_tiered_cache[K: Hashable, V](
    cache: TieredTTLCache[K, V],
    key: K,
    *,
    require_current_generation: bool = False,
) -> tuple[bool, Any, str, str]:
    """Check local then shared tier without computing; returns ``(hit, val, gen, key)``."""

    with cache._lock:
        local_entry = cache._entries.get(key)
    if not require_current_generation and local_entry is not None and _monotonic() < local_entry[0]:
        return True, local_entry[1], "", ""

    shared = cache._shared
    gen_key = shared._generation_key()
    entry_key = shared._entry_key(key)
    found = ttl_cache._take_prefetched(gen_key, entry_key)
    if found is None:
        backend = shared._backend()
        if getattr(backend, "supports_deferred_get_many", False) and cache.has_generation_entry(
            key
        ):
            # A pause between answers often expires the five-second local
            # copy. Keep the fallback in the same MGET as its generation,
            # but unpickle the homework graph only if it actually changed.
            found = backend.get_many([gen_key, entry_key], deferred_keys={entry_key})
        else:
            found = backend.get_many([gen_key, entry_key])
    generation = found.get(gen_key) or ""
    raw_entry = found.get(entry_key)
    from core.cache_backends import DeferredCacheValue

    if isinstance(raw_entry, DeferredCacheValue):
        if cache.refresh_if_generation_matches(key, generation):
            with cache._lock:
                refreshed = cache._entries.get(key)
            if refreshed is not None:
                return True, refreshed[1], generation, entry_key
        raw_entry = raw_entry.load()
    if (
        isinstance(raw_entry, tuple)
        and len(raw_entry) == 3
        and raw_entry[0] == generation
        and raw_entry[1] == repr(key)
        and isinstance(raw_entry[2], tuple)
        and len(raw_entry[2]) == 2
    ):
        computed_at, value = raw_entry[2]
        if _remember_tiered_value(cache, key, value, float(computed_at), generation):
            return True, value, generation, entry_key
    return False, None, generation, entry_key


def tiered_get_or_compute_deferred[K: Hashable, V](
    cache: TieredTTLCache[K, V],
    key: K,
    compute: Callable[[], V],
    *,
    require_current_generation: bool = False,
) -> V:
    """Like ``TieredTTLCache.get_or_compute``, deferring cold shared writes inside a POST scope."""

    from typing import cast

    hit, held, generation, entry_key = peek_tiered_cache(
        cache, key, require_current_generation=require_current_generation
    )
    if hit:
        return cast(V, held)
    value = compute()
    store_tiered_cache_value(
        cache,
        key,
        value,
        generation=generation,
        entry_key=entry_key,
    )
    return value


def bump_user_stamp_fast(user_id: int | None) -> None:
    """Bump a single learner's ``LearnerState`` user stamp in 1 Redis write (folding cold meta)."""

    if user_id is None:
        return
    uid = int(user_id)
    key = _user_stamp_key(uid)

    def _write_once(extra: dict[str, tuple[Any, int]] | None = None) -> None:
        try:
            backend: Any = caches["default"]
            stamp = uuid4().hex
            if extra:
                if callable(write := getattr(backend, "set_many_pickled", None)):
                    items: dict[str, tuple[bytes, int]] = {
                        k: (pickle.dumps(val, pickle.HIGHEST_PROTOCOL), ttl)
                        for k, (val, ttl) in extra.items()
                    }
                    items[key] = (
                        pickle.dumps(stamp, pickle.HIGHEST_PROTOCOL),
                        int(_LEARNER_STAMP_TIMEOUT),
                    )
                    write(items)
                    return
                merged = {k: val for k, (val, _) in extra.items()}
                merged[key] = stamp
                fallback_ttl = max(
                    int(LEARNER_STATE_TTL_SECONDS),
                    *(ttl for _, ttl in extra.values()),
                )
                backend.set_many(merged, fallback_ttl)
                return
            backend.set(key, stamp, _LEARNER_STAMP_TIMEOUT)
        except Exception:
            logger.warning("fast learner user stamp bump failed", exc_info=True)

    _write_once(_pop_pending_shared_cache_writes())
    try:
        if transaction.get_connection().in_atomic_block:
            transaction.on_commit(_write_once, robust=True)
    except Exception:
        logger.warning("fast learner user stamp on-commit hook failed", exc_info=True)


def invalidate_homework_submission_caches(
    student_id: int | None,
    enrollment_id: int | None,
) -> None:
    """Invalidate learner stamp, leaderboard breakdown, and member-home cache in 1 Redis EVAL."""

    if student_id is None:
        return
    try:
        from courses.views.course_leaderboard_breakdown import _enrollment_version_key

        backend: Any = caches["default"]
        stamp = uuid4().hex
        ttl = int(_LEARNER_STAMP_TIMEOUT)
        drop_home = not is_request_created_user(student_id)
        pending = _pop_pending_shared_cache_writes()
        if callable(write := getattr(backend, "set_many_pickled", None)):
            stamp_blob = pickle.dumps(stamp, pickle.HIGHEST_PROTOCOL)
            items: dict[str, tuple[bytes, int]] = {
                k: (pickle.dumps(val, pickle.HIGHEST_PROTOCOL), item_ttl)
                for k, (val, item_ttl) in pending.items()
            }
            items[_user_stamp_key(student_id)] = (stamp_blob, ttl)
            if enrollment_id:
                items[_enrollment_version_key(enrollment_id)] = (stamp_blob, ttl)
            if drop_home:
                # Overwrite with pickled None (1s TTL): ``cached_member_home_context``
                # checks ``isinstance(entry, dict)``, treating None as an immediate
                # miss without a second Redis DEL round trip.
                items[member_home_key(student_id)] = (
                    pickle.dumps(None, pickle.HIGHEST_PROTOCOL),
                    1,
                )
            write(items)
            return

        stamps: dict[str, Any] = {k: val for k, (val, _) in pending.items()}
        stamps[_user_stamp_key(student_id)] = stamp
        if enrollment_id:
            stamps[_enrollment_version_key(enrollment_id)] = stamp
        if drop_home:
            stamps[member_home_key(student_id)] = None
        fallback_ttl = (
            max(int(LEARNER_STATE_TTL_SECONDS), *(t for _, t in pending.values()))
            if pending
            else ttl
        )
        if len(stamps) == 1:
            only_key, only_val = next(iter(stamps.items()))
            backend.set(only_key, only_val, fallback_ttl)
        else:
            backend.set_many(stamps, fallback_ttl)
    except Exception:
        logger.warning("homework submission cache invalidation failed", exc_info=True)


def _homework_confirmation_json_parts(update_url: str) -> tuple[str, str]:
    split_url = urlsplit(update_url)
    validated = validate_payload(
        {
            "submission_id": 0,
            "update_scheme": split_url.scheme,
            "update_netloc": split_url.netloc,
            "update_path": split_url.path,
        }
    )
    placeholder = "__DTC_SUBMISSION_ID__"
    template = json.dumps(
        {**validated, "submission_id": placeholder},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    prefix, suffix = template.split(f'"{placeholder}"')
    return prefix, suffix


def _persist_submission_cte(
    *,
    submission: Submission,
    enrollment: Enrollment,
    new_enrollment: bool,
    answers: list[Answer],
    update_url: str,
    submitted_draft: tuple[int, int, Any] | None = None,
    unseeded_draft_key: str | None = None,
    clear_draft_key: str | None = None,
) -> bool:
    """Atomically lock homework, guard/clear draft, upsert enrollment/submission/answers & jobs."""

    connection = connections[submission._state.db or "default"]
    using = connection.alias
    quote = connection.ops.quote_name
    hw = submission.homework
    user = submission.student
    submitted_at = submission.submitted_at or timezone.now()
    submission.submitted_at = submitted_at

    hw_table = quote(Homework._meta.db_table)
    sub_table = quote(Submission._meta.db_table)
    enr_table = quote(Enrollment._meta.db_table)
    ans_table = quote(Answer._meta.db_table)
    draft_table = quote(HomeworkDraft._meta.db_table)

    lock_where = ["id = %s", "state = %s", "due_date = %s"]
    params: list[Any] = [hw.pk, hw.state, hw.due_date]

    if hw.course.requires_registration_approval and not getattr(user, "is_staff", False):
        reg_table = quote(CourseRegistration._meta.db_table)
        lock_where.append(
            f"EXISTS (SELECT 1 FROM {reg_table} "
            "WHERE course_id = %s AND email_normalized = %s AND status = %s)"
        )
        params.extend(
            [hw.course_id, normalized_user_email(user), CourseRegistration.Status.APPROVED]
        )

    cleaned_links = submission.learning_in_public_links
    if cleaned_links:
        proj_table = quote(Project._meta.db_table)
        proj_sub_table = quote(ProjectSubmission._meta.db_table)
        lock_where.append(
            f"NOT EXISTS (SELECT 1 FROM {enr_table} "
            "WHERE student_id = %s AND course_id = %s AND disable_learning_in_public = TRUE)"
        )
        params.extend([submission.student_id, hw.course_id])
        lock_where.append(
            f"NOT EXISTS (SELECT 1 FROM {sub_table} s "
            f"INNER JOIN {hw_table} h ON h.id = s.homework_id "
            "WHERE s.student_id = %s AND h.course_id = %s "
            f"AND s.id IS DISTINCT FROM (SELECT es.id FROM {sub_table} es "
            "WHERE es.homework_id = %s AND es.student_id = %s ORDER BY es.id ASC LIMIT 1) "
            "AND s.learning_in_public_links IS NOT NULL "
            "AND s.learning_in_public_links::jsonb ?| %s::text[])"
        )
        params.extend(
            [
                submission.student_id,
                hw.course_id,
                hw.pk,
                submission.student_id,
                list(cleaned_links),
            ]
        )
        lock_where.append(
            f"NOT EXISTS (SELECT 1 FROM {proj_sub_table} ps "
            f"INNER JOIN {proj_table} p ON p.id = ps.project_id "
            "WHERE ps.student_id = %s AND p.course_id = %s "
            "AND ps.volunteer_review_only = FALSE "
            "AND ps.learning_in_public_links IS NOT NULL "
            "AND ps.learning_in_public_links::jsonb ?| %s::text[])"
        )
        params.extend([submission.student_id, hw.course_id, list(cleaned_links)])

    clauses: list[str] = [
        f"locked AS (UPDATE {hw_table} SET id = id WHERE {' AND '.join(lock_where)} RETURNING id)"
    ]

    if submitted_draft is not None:
        draft_id, draft_rev, draft_token = submitted_draft
        clauses.append(
            f"consumed AS (DELETE FROM {draft_table} "
            "WHERE id = %s AND revision = %s AND token = %s::uuid "
            "AND EXISTS (SELECT 1 FROM locked) RETURNING id)"
        )
        params.extend([draft_id, draft_rev, str(draft_token)])
        clauses.append(
            "gate AS (SELECT EXISTS (SELECT 1 FROM locked) "
            "AND EXISTS (SELECT 1 FROM consumed) AS ok)"
        )
        draft_ok_sql = "EXISTS (SELECT 1 FROM consumed)"
    elif unseeded_draft_key is not None:
        clauses.append(
            f"conflict_draft AS (SELECT 1 FROM {draft_table} "
            "WHERE user_id = %s AND assignment_key = %s)"
        )
        params.extend([submission.student_id, unseeded_draft_key])
        clauses.append(
            "gate AS (SELECT EXISTS (SELECT 1 FROM locked) "
            "AND NOT EXISTS (SELECT 1 FROM conflict_draft) AS ok)"
        )
        draft_ok_sql = "NOT EXISTS (SELECT 1 FROM conflict_draft)"
    else:
        clauses.append("gate AS (SELECT EXISTS (SELECT 1 FROM locked) AS ok)")
        draft_ok_sql = "TRUE"

    if clear_draft_key is not None:
        clauses.append(
            f"cleared AS (DELETE FROM {draft_table} "
            "WHERE user_id = %s AND assignment_key = %s AND (SELECT ok FROM gate))"
        )
        params.extend([submission.student_id, clear_draft_key])

    if not new_enrollment and enrollment.pk is not None:
        clauses.append("enrolled AS (SELECT NULL::bigint AS id WHERE FALSE)")
        clauses.append(
            "resolved_enrollment AS (SELECT %s::bigint AS id WHERE (SELECT ok FROM gate))"
        )
        params.append(enrollment.pk)
    else:
        display_name = enrollment.display_name or generate_random_name()
        enrollment.display_name = display_name
        clauses.append(
            f"enrolled AS (INSERT INTO {enr_table} ("
            '"student_id", "course_id", "enrollment_date", "display_name", '
            '"display_on_leaderboard", "display_public_profile", "position_on_leaderboard", '
            '"certificate_name", "total_score", "certificate_url", "disable_learning_in_public"'
            ") SELECT %s, %s, %s, %s, TRUE, FALSE, NULL, NULL, 0, NULL, %s "
            "WHERE (SELECT ok FROM gate) "
            'ON CONFLICT ("student_id", "course_id") DO NOTHING RETURNING id)'
        )
        params.extend(
            [
                submission.student_id,
                hw.course_id,
                submitted_at,
                display_name,
                bool(enrollment.disable_learning_in_public),
            ]
        )
        clauses.append(
            "resolved_enrollment AS ("
            "SELECT id FROM enrolled "
            f"UNION ALL SELECT id FROM {enr_table} "
            "WHERE student_id = %s AND course_id = %s AND (SELECT ok FROM gate) "
            "AND NOT EXISTS (SELECT 1 FROM enrolled) LIMIT 1)"
        )
        params.extend([submission.student_id, hw.course_id])

    lip_json = (
        json.dumps(submission.learning_in_public_links)
        if submission.learning_in_public_links is not None
        else None
    )
    problems_comments = submission.problems_comments or ""
    faq_contribution = submission.faq_contribution or ""

    clauses.append(
        f"existing_sub AS (SELECT id, enrollment_id FROM {sub_table} "
        "WHERE homework_id = %s AND student_id = %s AND (SELECT ok FROM gate) "
        "ORDER BY id ASC LIMIT 1)"
    )
    params.extend([hw.pk, submission.student_id])

    clauses.append(
        f"updated_sub AS (UPDATE {sub_table} AS s SET "
        '"submitted_at" = %s, "homework_link" = %s, "learning_in_public_links" = %s::jsonb, '
        '"time_spent_lectures" = %s, "time_spent_homework" = %s, '
        '"problems_comments" = %s, "faq_contribution_url" = %s '
        "FROM existing_sub WHERE s.id = existing_sub.id AND (SELECT ok FROM gate) "
        "RETURNING s.id, s.enrollment_id, TRUE AS was_update)"
    )
    params.extend(
        [
            submitted_at,
            submission.homework_link,
            lip_json,
            submission.time_spent_lectures,
            submission.time_spent_homework,
            problems_comments,
            submission.faq_contribution_url,
        ]
    )

    clauses.append(
        f"inserted_sub AS (INSERT INTO {sub_table} ("
        '"homework_id", "student_id", "enrollment_id", "homework_link", '
        '"learning_in_public_links", "time_spent_lectures", "time_spent_homework", '
        '"problems_comments", "faq_contribution", "faq_contribution_url", '
        '"submitted_at", "questions_score", "faq_score", "learning_in_public_score", "total_score"'
        ") SELECT %s, %s, re.id, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, 0, 0, 0, 0 "
        "FROM resolved_enrollment re "
        "WHERE (SELECT ok FROM gate) AND NOT EXISTS (SELECT 1 FROM existing_sub) "
        "RETURNING id, enrollment_id, FALSE AS was_update)"
    )
    params.extend(
        [
            hw.pk,
            submission.student_id,
            submission.homework_link,
            lip_json,
            submission.time_spent_lectures,
            submission.time_spent_homework,
            problems_comments,
            faq_contribution,
            submission.faq_contribution_url,
            submitted_at,
        ]
    )

    clauses.append(
        "saved AS ("
        "SELECT id, enrollment_id, was_update FROM updated_sub "
        "UNION ALL SELECT id, enrollment_id, was_update FROM inserted_sub)"
    )

    if answers:
        values_placeholders = ", ".join("(%s::bigint, %s::text)" for _ in answers)
        clauses.append(
            f"answered AS (INSERT INTO {ans_table} "
            '("submission_id", "question_id", "answer_text", "is_correct") '
            f"SELECT saved.id, v.question_id, v.answer_text, FALSE "
            f"FROM saved CROSS JOIN (VALUES {values_placeholders}) AS v(question_id, answer_text) "
            'ON CONFLICT ("submission_id", "question_id") '
            'DO UPDATE SET "answer_text" = EXCLUDED."answer_text")'
        )
        for ans in answers:
            params.extend([ans.question_id, ans.answer_text])

    select_cols = [
        "EXISTS (SELECT 1 FROM locked)",
        draft_ok_sql,
        "(SELECT id FROM saved)",
        "(SELECT enrollment_id FROM saved)",
        "COALESCE((SELECT was_update FROM saved), FALSE)",
        "pg_current_wal_insert_lsn()::text",
    ]

    if update_url:
        get_handler(HOMEWORK_CONFIRMATION_HANDLER)
        if new_enrollment or enrollment.pk is None:
            get_handler(ENROLLMENT_CONFIRMATION_HANDLER)
        payload_prefix, payload_suffix = _homework_confirmation_json_parts(update_url)
        sanitized_ts = mail_idempotency_key(submitted_at.isoformat())
        corr_id = current_context().correlation_id or ""
        job_table = quote(JobIntent._meta.db_table)
        now = timezone.now()
        clauses.append(
            f"queued AS (INSERT INTO {job_table} ("
            '"id", "handler", "key_hash", "payload", "payload_hash", '
            '"status", "attempts", "max_attempts", "available_at", '
            '"lease_token", "lease_expires_at", "correlation_id", '
            '"external_id", "last_error", "created_at", "updated_at"'
            ") "
            "SELECT %s::uuid, %s, "
            "encode(sha256(%s::bytea || convert_to(%s || saved.id::text || %s, 'UTF8')), 'hex'), "
            "(%s || saved.id::text || %s)::jsonb, "
            "encode(sha256(convert_to(%s || saved.id::text || %s, 'UTF8')), 'hex'), "
            "%s, 0, %s, %s, NULL::uuid, NULL::timestamptz, %s, '', '', %s, %s "
            "FROM saved "
            "UNION ALL "
            "SELECT %s::uuid, %s, "
            "encode(sha256(%s::bytea || convert_to("
            "'homework-enrollment:' || enrolled.id::text, 'UTF8')), 'hex'), "
            "('{\"enrollment_id\":' || enrolled.id::text || '}')::jsonb, "
            "encode(sha256(convert_to("
            "'{\"enrollment_id\":' || enrolled.id::text || '}', 'UTF8')), 'hex'), "
            "%s, 0, %s, %s, NULL::uuid, NULL::timestamptz, %s, '', '', %s, %s "
            "FROM enrolled "
            'ON CONFLICT ("key_hash") DO NOTHING RETURNING id)'
        )
        params.extend(
            [
                str(uuid4()),
                HOMEWORK_CONFIRMATION_HANDLER,
                _JOB_KEY_DOMAIN_PREFIX,
                "homework-submission:",
                f":{sanitized_ts}",
                payload_prefix,
                payload_suffix,
                payload_prefix,
                payload_suffix,
                JobIntent.Status.PENDING,
                HOMEWORK_CONFIRMATION_MAX_ATTEMPTS,
                now,
                corr_id,
                now,
                now,
                str(uuid4()),
                ENROLLMENT_CONFIRMATION_HANDLER,
                _JOB_KEY_DOMAIN_PREFIX,
                JobIntent.Status.PENDING,
                HOMEWORK_CONFIRMATION_MAX_ATTEMPTS,
                now,
                corr_id,
                now,
                now,
            ]
        )
        select_cols.append("ARRAY(SELECT id FROM queued)")

    prior_wrote = request_has_written()
    with connection.cursor() as cursor:
        cursor.execute(f"WITH {', '.join(clauses)} SELECT {', '.join(select_cols)}", params)
        row = cursor.fetchone()

    assert row is not None
    locked_ok, draft_ok, saved_id, saved_enrollment_id, was_update, insert_lsn, *rest = row
    if not locked_ok:
        if not prior_wrote:
            _wrote_in_request.set(False)
        raise EnrollmentRace
    if not draft_ok:
        if not prior_wrote:
            _wrote_in_request.set(False)
        raise DraftConflict
    if saved_id is None or saved_enrollment_id is None:
        if not prior_wrote:
            _wrote_in_request.set(False)
        raise EnrollmentRace

    submission.id = int(saved_id)
    submission.enrollment_id = int(saved_enrollment_id)
    enrollment.id = int(saved_enrollment_id)
    note_primary_autocommit_lsn(connection, insert_lsn)
    job_ids = rest[0] if rest else []

    if connection.in_atomic_block:
        # Ensure subsequent reads inside the same transaction (e.g. TestCase)
        # do not read a pre-submit LearnerState before on_commit fires.
        invalidate_homework_submission_caches(submission.student_id, submission.enrollment_id)

        def after_commit() -> None:
            invalidate_homework_submission_caches(submission.student_id, submission.enrollment_id)
            for job_id in job_ids:
                _best_effort_submit(job_id)

        transaction.on_commit(after_commit, using=using, robust=True)
    else:
        invalidate_homework_submission_caches(submission.student_id, submission.enrollment_id)
        for job_id in job_ids:
            _best_effort_submit(job_id)
    return bool(was_update)


def persist_module_submission(
    inputs: SubmissionInputs,
    answers: list[Answer],
    submitted_draft: tuple[int, int, Any] | None,
    update_url: str,
    *,
    unseeded_draft_key: str | None = None,
) -> bool:
    """Persist the submission, answers, and mail intents with the draft revision check."""

    return _persist_submission_cte(
        submission=inputs.submission,
        enrollment=inputs.enrollment,
        new_enrollment=inputs.new_enrollment,
        answers=answers,
        update_url=update_url,
        submitted_draft=submitted_draft,
        unseeded_draft_key=unseeded_draft_key,
    )


@dataclass(frozen=True)
class CohortSubmissionInputs:
    submission: Submission
    is_update: bool
    enrollment: Enrollment
    new_enrollment: bool
    wall_clear: bool
    is_self_paced_practice: bool
    used_links: set[str]


def _load_cohort_submission_inputs_impl(
    homework: Homework,
    user: Any,
    *,
    family_runs_self_paced: bool = False,
    check_used_links: bool = False,
    allocate_sequences: bool = False,
    using: str | None = None,
) -> tuple[Homework | None, CohortSubmissionInputs | None]:
    qs_submissions = Submission.objects.using(using) if using else Submission.objects.all()
    qs_enrollments = Enrollment.objects.using(using) if using else Enrollment.objects.all()
    qs_regs = CourseRegistration.objects.using(using) if using else CourseRegistration.objects.all()
    qs_projects = (
        ProjectSubmission.objects.using(using) if using else ProjectSubmission.objects.all()
    )
    qs_hw = Homework.objects.using(using) if using else Homework.objects.all()

    submissions = qs_submissions.filter(homework_id=homework.pk, student=user).order_by("pk")
    enrollments = qs_enrollments.filter(course_id=homework.course_id, student=user).order_by("pk")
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
        "_enrollment_id": (
            Coalesce(
                Subquery(enrollments.values("pk")[:1]),
                _next_id(Enrollment),
                output_field=BigIntegerField(),
            )
            if allocate_sequences
            else Subquery(enrollments.values("pk")[:1])
        ),
        "_lip_disabled": Subquery(enrollments.values("disable_learning_in_public")[:1]),
    }
    if allocate_sequences:
        annotations["_submission_id"] = Coalesce(
            Subquery(submissions.values("pk")[:1]),
            _next_id(Submission),
            output_field=BigIntegerField(),
        )
    email = normalized_user_email(user)
    needs_approval = homework.course.requires_registration_approval and not user.is_staff
    if needs_approval:
        annotations["_approved"] = Exists(
            qs_regs.filter(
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
            qs_regs.filter(reg_filter, course_id=homework.course_id)
        )
        annotations["_has_self_paced_enr"] = Exists(
            qs_enrollments.filter(
                student=user,
                course__course_id=homework.course.course_id,
                course__delivery_mode=DeliveryMode.SELF_PACED,
            )
        )
    if check_used_links and homework.learning_in_public_cap:
        other_homeworks = (
            qs_submissions.filter(
                student=user,
                homework__course_id=homework.course_id,
                learning_in_public_links__isnull=False,
            )
            .exclude(pk__in=submissions.values("pk")[:1])
            .order_by()
        )
        other_projects = qs_projects.filter(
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
        qs_hw.select_related("course__course")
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
    if isinstance(previous, str):
        previous = json.loads(previous)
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
    if isinstance(used_links_raw, str):
        used_links_raw = json.loads(used_links_raw)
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


def load_cohort_submission_inputs(
    homework: Homework,
    user: Any,
    *,
    family_runs_self_paced: bool = False,
    check_used_links: bool = False,
    using: str | None = None,
) -> tuple[Homework | None, CohortSubmissionInputs | None]:
    """Load cohort-submit learner inputs in one standby-safe query (no sequence writes)."""

    return _load_cohort_submission_inputs_impl(
        homework,
        user,
        family_runs_self_paced=family_runs_self_paced,
        check_used_links=check_used_links,
        allocate_sequences=False,
        using=using,
    )


def load_cohort_submission_inputs_for_update(
    homework: Homework,
    user: Any,
    *,
    family_runs_self_paced: bool = False,
    check_used_links: bool = False,
) -> tuple[Homework | None, CohortSubmissionInputs | None]:
    """Load fresh homework and all cohort-submit learner inputs in one primary query."""

    return _load_cohort_submission_inputs_impl(
        homework,
        user,
        family_runs_self_paced=family_runs_self_paced,
        check_used_links=check_used_links,
        allocate_sequences=True,
        using="default",
    )


def persist_cohort_submission(
    inputs: CohortSubmissionInputs,
    answers: list[Answer],
    *,
    draft_key: str,
    update_url: str,
) -> bool:
    """Persist cohort homework submission, answers, draft clear, and mail intents in one CTE."""

    return _persist_submission_cte(
        submission=inputs.submission,
        enrollment=inputs.enrollment,
        new_enrollment=inputs.new_enrollment,
        answers=answers,
        update_url=update_url,
        clear_draft_key=draft_key,
    )
