"""The cohort-free module homework page and its per-question draft endpoint.

``/courses/<course>/<module>/homework`` is the one canonical, indexable page
of a shared module's homework: the homework as course content.  Which
cohort's homework it shows and what the reader may do with it are decided in
:mod:`courses.services.module_homework`; this module renders and accepts the
inline answers, the review-and-submit, and the practice drafts.

Every shared course has the page (owner 2026-12-10: between cohorts the
cohort-free pages are the self-paced course and homework is part of the
content): anonymous readers see the questions, signed-in readers practise.
``Course.embedded_homework`` decides one thing only -- whether a *running*
cohort's open homework is answered and submitted here.  Without it that
homework keeps its cohort page, and this page sends its learner there.

An anonymous response is the same for every visitor and carries only the
public question serializer's output, so it is page-cacheable.  Anything a
signed-in reader sees is private.
"""

from __future__ import annotations

import contextlib
import posixpath
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from community_base.homework_steps.models import HomeworkDraft
from community_base.homework_steps.services import (
    DraftConflict,
    _bounded,
    find_draft,
    save_answer,
    validate_answer,
    validate_assignment,
    validate_final_field,
)
from community_base.homework_steps.types import Assignment, QuestionResult
from community_base.homework_steps.types import Question as StepQuestion
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, router, transaction
from django.db.models import Case, Count, Exists, OuterRef, Q, When
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from core.shared_public_cache import CONTENT_VALUE_TTL_SECONDS, shared_public_value
from core.ttl_cache import SharedTTLCache
from course_management.observability import record_event
from courses.course_state import cohort_last_deadlines, homework_is_live, live_cohort_is_running
from courses.models import (
    Cohort,
    CohortSharedModule,
    Course,
    CourseRegistration,
    DeliveryMode,
    Enrollment,
    SharedLesson,
    SharedModule,
)
from courses.models.cohort import User
from courses.models.homework import Answer, Homework, HomeworkState, Question, Submission
from courses.models.project import Project, ProjectState
from courses.registration_wall import registration_wall_blocks_user
from courses.services.course_rail import (
    NAVIGATION_LESSON_DEFERRED_FIELDS,
    RAIL_MODULE_DEFERRED_FIELDS,
    course_rail,
    lessons_of,
)
from courses.services.deadline_availability import homework_accepting_submissions
from courses.services.enrollment_flags import learning_in_public_disabled
from courses.services.learner_state import (
    AnswerSnapshot,
    DraftSnapshot,
    EnrollmentSnapshot,
    SubmissionSnapshot,
    bump_learner_for_user,
    bump_learner_state,
    coalesce_learner_invalidation,
)
from courses.services.module_homework import (
    _FENCED_CODE_RE,
    _MARKDOWN_LINK_RE,
    BLOCKED,
    CLOSEST_MATCH_NOTE,
    LIVE,
    PRACTICE,
    PUBLIC,
    SUBMITTED,
    EnrollmentRace,
    HomeworkSections,
    PgArraySubquery,
    PublicQuestion,
    ReaderEnrollments,
    _PgJsonArraySubquery,
    answer_mode,
    archive_placement,
    embedded_homework_enabled,
    homework_github_url,
    homework_sections,
    is_closest_match_question,
    load_module_submission_inputs,
    lock_module_homework,
    module_homework_path,
    module_homework_placement,
    module_homework_step_path,
    module_homework_write_placement,
    next_cohort_start,
    persist_module_submission,
    practice_assignment,
    public_questions,
    reader_enrollments,
    serialize_public_question,
    split_question_sections,
    strip_submit_results_section,
)
from courses.views.homework_confirmation import build_homework_update_url
from courses.views.homework_context import (
    _HOMEWORK_PAGE_TTL_SECONDS,
    _savepoint_scope,
    batch_homework_default_reads,
    build_rail_from_modules,
    has_prefetched_shared_hit,
    prime_module_rail_attempts,
)
from courses.views.homework_post_fields import apply_module_submission_fields
from courses.views.homework_steps import (
    LEARNING_IN_PUBLIC_KEY,
    DtcHomeworkStepsAdapter,
    build_state_assignment,
    draft_answers_with,
    learning_in_public_cap,
    learning_in_public_links_from_answer,
    option_key,
    question_key,
    question_result,
    save_draft_form,
)

#: Modes in which the reader's inputs are live and autosave.
EDITABLE_MODES = frozenset({LIVE, PRACTICE})


@dataclass(frozen=True)
class PreparedQuestionMeta:
    question: PublicQuestion
    prompt_html: str
    prompt_label: str
    lead_html: str
    options_in_prompt: bool
    closest_match_note: str
    step_url: str
    save_url: str


@dataclass(frozen=True)
class ModuleHomeworkItemBundle:
    homework_id: int
    public_questions: tuple[PublicQuestion, ...]
    full_questions: tuple[Question, ...]
    sections: HomeworkSections
    question_meta: tuple[PreparedQuestionMeta, ...]
    practice_assignment: Assignment
    github_url: str
    lip_save_url: str


@dataclass(frozen=True)
class ModuleHomeworkPublicBundle:
    """Viewer-independent rows and rendered fragments for a module homework page."""

    course: Course
    module: SharedModule
    rail_modules: tuple[SharedModule, ...]
    lessons: tuple[SharedLesson, ...]
    placements: tuple[CohortSharedModule, ...]
    homeworks: dict[int, ModuleHomeworkItemBundle]
    module_projects_by_cohort: dict[int, tuple[Project, ...]]
    cohort_last_deadlines: dict[int, date | None]
    family_runs_self_paced: bool
    live_start_dates: tuple[date, ...]
    intro_step_url: str
    review_step_url: str
    archive_placement: CohortSharedModule | None
    archive_homework_url: str


_MODULE_HOMEWORK_BUNDLE_CACHE: SharedTTLCache[
    tuple[str, str, tuple[str, ...]], ModuleHomeworkPublicBundle
] = SharedTTLCache(
    "courses.module_homework_bundle",
    ttl_seconds=_HOMEWORK_PAGE_TTL_SECONDS,
    invalidated_by_labels=frozenset(
        {
            "courses.course",
            "courses.cohort",
            "courses.homework",
            "courses.question",
            "courses.cohortsharedmodule",
            "courses.sharedmodule",
            "courses.sharedcurriculum",
            "courses.sharedlesson",
            "courses.project",
            "cb_coursework.reviewcriteriaset",
        }
    ),
)


def module_homework_bundle_cache_entry(
    course_slug: str, module_slug: str
) -> tuple[
    SharedTTLCache[tuple[str, str, tuple[str, ...]], ModuleHomeworkPublicBundle],
    tuple[str, str, tuple[str, ...]],
]:
    return (_MODULE_HOMEWORK_BUNDLE_CACHE, (course_slug, module_slug, _savepoint_scope()))


def has_prefetched_module_homework_bundle(course_slug: str, module_slug: str) -> bool:
    cache_obj, cache_key = module_homework_bundle_cache_entry(course_slug, module_slug)
    return has_prefetched_shared_hit(cache_obj, cache_key)


@dataclass
class QuestionRow:
    question: PublicQuestion
    value: str = ""
    selected: frozenset[str] = frozenset()
    result: QuestionResult | None = None
    save_url: str = ""
    #: The authored ``Question N`` section of the instructions, rendered,
    #: and its heading, which labels the question.
    prompt_html: str = ""
    prompt_label: str = ""
    #: Authored text between the previous question and this one.
    lead_html: str = ""
    #: The authored section already lists every option, so the public view
    #: draws no second list.
    options_in_prompt: bool = False
    #: Closest-match guidance shown inline on numerical/float choice questions.
    closest_match_note: str = ""


@dataclass(frozen=True)
class HomeworkStep:
    """One navigable subpart of a module homework page."""

    key: str
    title: str
    url: str
    kind: str  # "intro" | "question" | "review"
    current: bool = False
    done: bool = False
    row: QuestionRow | None = None


@dataclass
class EmbeddedHomework:
    """Everything one reader's render of one module's homework needs."""

    course: Course
    module: SharedModule
    placement: CohortSharedModule
    mode: str
    rows: list[QuestionRow]
    draft: HomeworkDraft | DraftSnapshot | None = None
    assignment: Assignment | None = None
    final_fields: list[dict[str, object]] = field(default_factory=list)
    learning_in_public: dict[str, object] | None = None
    submission: Submission | SubmissionSnapshot | None = None
    sections: HomeworkSections = field(default_factory=HomeworkSections)
    #: Rows already read for a signed-in reader, handed to the rail's
    #: ``learner_homework_state`` so it reads none of them again (intake
    #: 2a615bbd).  ``None`` means "not read".
    enrollment: Enrollment | EnrollmentSnapshot | None = None
    full_questions: list[Question] | None = None
    answers: list[Any] | None = None

    @property
    def cohort(self) -> Cohort:
        return self.placement.cohort

    @property
    def homework(self) -> Homework:
        homework = self.placement.terminal_homework
        assert homework is not None
        return homework

    @property
    def editable(self) -> bool:
        return self.mode in EDITABLE_MODES


def _has_relative_markdown_link(markdown: str, source_path: str) -> bool:
    if not markdown or not source_path:
        return False
    fenced_ranges = tuple((m.start(), m.end()) for m in _FENCED_CODE_RE.finditer(markdown))
    for match in _MARKDOWN_LINK_RE.finditer(markdown):
        if any(start <= match.start() < end for start, end in fenced_ranges):
            continue
        target = match.group(2).strip()
        if target.startswith("<") and ">" in target:
            target_value, _ = target[1:].split(">", 1)
        else:
            target_value, _, _ = target.partition(" ")
        parsed = urlsplit(target_value)
        if (
            not parsed.scheme
            and not parsed.netloc
            and parsed.path
            and not parsed.path.startswith("/")
        ):
            return True
    return False


def _rewrite_bundle_markdown_links(
    course: Course,
    homework: Homework,
    markdown: str,
    public_urls: dict[str, str],
) -> str:
    source_path = homework.instructions_source_path or ""
    if not markdown or not source_path or not _has_relative_markdown_link(markdown, source_path):
        return markdown

    from courses.services.lesson_content import canonical_github_source_url

    repo_url = getattr(course, "github_repo_url", "") or ""
    if not repo_url and homework.instructions_url:
        parsed_instr = urlsplit(homework.instructions_url)
        parts = [part for part in parsed_instr.path.split("/") if part]
        if len(parts) >= 2 and parsed_instr.netloc.lower() == "github.com":
            repo_url = f"https://github.com/{parts[0]}/{parts[1]}"

    commit_ref = homework.source_commit_sha or "main"
    fenced_ranges = tuple((m.start(), m.end()) for m in _FENCED_CODE_RE.finditer(markdown))

    def _replace_link(match: re.Match[str]) -> str:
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

    return _MARKDOWN_LINK_RE.sub(_replace_link, markdown)


def _build_sections_from_rewritten(
    course: Course,
    homework: Homework,
    bound: tuple[PublicQuestion, ...],
    public_urls: dict[str, str],
) -> HomeworkSections:
    from courses.registration import render_markdown

    markdown = homework.instructions_markdown or ""
    if not markdown.strip():
        return HomeworkSections()
    rewritten = _rewrite_bundle_markdown_links(course, homework, markdown, public_urls)
    intro, sections, closing = split_question_sections(rewritten)
    if intro:
        first_line, _, rest = intro.partition("\n")
        if (
            first_line.startswith(("# ", "## "))
            and first_line.lstrip("#").strip().casefold() == homework.title.strip().casefold()
        ):
            intro = rest.lstrip("\n")
    numbers = [number for number, _, _ in sections]
    if not sections or numbers != list(range(1, len(sections) + 1)) or len(sections) > len(bound):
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


def _is_postgresql() -> bool:
    return transaction.get_connection().vendor == "postgresql"


def _module_homework_bundle(
    course_slug: str,
    module_slug: str,
    *,
    user: Any = None,
) -> ModuleHomeworkPublicBundle:
    cache_obj, cache_key = module_homework_bundle_cache_entry(course_slug, module_slug)
    batch_homework_default_reads([(cache_obj, cache_key)], user=user)

    def compute() -> ModuleHomeworkPublicBundle:
        published_lessons_q = Q(lessons__published=True, lessons__retired_at__isnull=True)
        modules = (
            SharedModule.objects.filter(
                curriculum__course__slug=course_slug,
                curriculum__course__visible=True,
                published=True,
            )
            .select_related("curriculum", "curriculum__course")
            .defer(*RAIL_MODULE_DEFERRED_FIELDS)
            .annotate(lesson_count=Count("lessons", filter=published_lessons_q))
            .order_by("position", "id")
        )
        if _is_postgresql():
            family_cohorts = Cohort.objects.filter(course_id=OuterRef("curriculum__course_id"))
            live_dates = (
                family_cohorts.filter(
                    visible=True, delivery_mode=DeliveryMode.LIVE, start_date__isnull=False
                )
                .order_by("start_date")
                .values("start_date")
            )
            # Compute the family's flags only on the current rail row.
            modules = modules.annotate(
                family_runs_self_paced=Case(
                    When(
                        slug=module_slug,
                        then=Exists(family_cohorts.filter(delivery_mode=DeliveryMode.SELF_PACED)),
                    )
                ),
                live_start_dates=Case(When(slug=module_slug, then=PgArraySubquery(live_dates))),
            )
        all_modules = list(modules)
        module = next((item for item in all_modules if item.slug == module_slug), None)
        if module is None:
            raise Http404(f"No shared module named {module_slug!r}.")
        course = module.curriculum.course
        rail_modules = tuple(item for item in all_modules if item.retired_at is None)

        placements = tuple(
            CohortSharedModule.objects.filter(
                shared_module_id=module.pk,
                cohort__visible=True,
                terminal_homework__isnull=False,
            )
            .select_related("cohort", "terminal_homework")
            .annotate(
                has_module_projects=Exists(
                    Project.objects.filter(
                        course_id=OuterRef("cohort_id"), shared_module_id=module.pk
                    ).exclude(state=ProjectState.CLOSED.value)
                )
            )
            .order_by("-cohort__year", "-cohort__identifier")
        )
        for placement in placements:
            placement.shared_module = module
            if placement.cohort.course_id == course.pk:
                placement.cohort.course = course
            if (
                placement.terminal_homework is not None
                and placement.terminal_homework.course_id == placement.cohort_id
            ):
                placement.terminal_homework.course = placement.cohort

        needs_curriculum_link_map = any(
            placement.terminal_homework is not None
            and _has_relative_markdown_link(
                placement.terminal_homework.instructions_markdown or "",
                placement.terminal_homework.instructions_source_path or "",
            )
            for placement in placements
        )

        public_urls: dict[str, str] = {}
        if needs_curriculum_link_map:
            for mod in rail_modules:
                mod_url = f"/courses/{course.slug}/{mod.slug}"
                if mod.source_path:
                    public_urls[mod.source_path] = mod_url
                    parent = str(PurePosixPath(mod.source_path).parent)
                    if parent and parent != ".":
                        public_urls[f"{parent}/README.md"] = mod_url
            curriculum_lessons = list(
                SharedLesson.objects.filter(
                    module__curriculum_id=module.curriculum_id,
                    module__published=True,
                    module__retired_at__isnull=True,
                    published=True,
                    retired_at__isnull=True,
                )
                .select_related("module")
                .defer(
                    *NAVIGATION_LESSON_DEFERRED_FIELDS,
                    *(f"module__{f}" for f in RAIL_MODULE_DEFERRED_FIELDS),
                )
                .order_by("position", "id")
            )
            for lesson in curriculum_lessons:
                if lesson.source_path:
                    public_urls[lesson.source_path] = (
                        f"/courses/{course.slug}/{lesson.module.slug}/{lesson.slug}"
                    )
            lessons = tuple(item for item in curriculum_lessons if item.module_id == module.pk)
        else:
            lessons = tuple(
                SharedLesson.objects.filter(
                    module_id=module.pk,
                    published=True,
                    retired_at__isnull=True,
                )
                .defer(*NAVIGATION_LESSON_DEFERRED_FIELDS)
                .order_by("position", "id")
            )

        distinct_homeworks: dict[int, Homework] = {}
        for placement in placements:
            hw = placement.terminal_homework
            if hw is not None and hw.pk not in distinct_homeworks:
                distinct_homeworks[hw.pk] = hw

        questions_by_hw: dict[int, list[Question]] = {hid: [] for hid in distinct_homeworks}
        if distinct_homeworks:
            for q in Question.objects.filter(
                homework_id__in=list(distinct_homeworks.keys())
            ).order_by("id"):
                questions_by_hw[q.homework_id].append(q)

        homework_bundles: dict[int, ModuleHomeworkItemBundle] = {}
        for hw_id, hw in distinct_homeworks.items():
            full_qs = tuple(questions_by_hw[hw_id])
            pub_qs = tuple(
                serialize_public_question(q, idx) for idx, q in enumerate(full_qs, start=1)
            )
            sections = _build_sections_from_rewritten(course, hw, pub_qs, public_urls)
            q_meta: list[PreparedQuestionMeta] = []
            for pub_q in pub_qs:
                p_html = sections.prompts.get(pub_q.key, "")
                p_label = sections.labels.get(pub_q.key, "")
                l_html = sections.leads.get(pub_q.key, "")
                opts_in_prompt = bool(p_html) and all(
                    escape(option.label) in p_html for option in pub_q.options
                )
                c_note = CLOSEST_MATCH_NOTE if is_closest_match_question(pub_q) else ""
                q_meta.append(
                    PreparedQuestionMeta(
                        question=pub_q,
                        prompt_html=p_html,
                        prompt_label=p_label,
                        lead_html=l_html,
                        options_in_prompt=opts_in_prompt,
                        closest_match_note=c_note,
                        step_url=module_homework_step_path(course, module, pub_q.key),
                        save_url=reverse(
                            "embedded_homework_answer",
                            kwargs={"homework_id": hw_id, "question_key": pub_q.key},
                        ),
                    )
                )
            homework_bundles[hw_id] = ModuleHomeworkItemBundle(
                homework_id=hw_id,
                public_questions=pub_qs,
                full_questions=full_qs,
                sections=sections,
                question_meta=tuple(q_meta),
                practice_assignment=practice_assignment(module, list(pub_qs)),
                github_url=homework_github_url(hw),
                lip_save_url=reverse(
                    "embedded_homework_answer",
                    kwargs={"homework_id": hw_id, "question_key": LEARNING_IN_PUBLIC_KEY},
                ),
            )

        if _is_postgresql():
            family_runs_self_paced = bool(getattr(module, "family_runs_self_paced", False))
            live_start_dates = tuple(getattr(module, "live_start_dates", None) or ())
        else:
            cohort_rows = list(
                Cohort.objects.filter(course_id=course.pk).only(
                    "id", "visible", "delivery_mode", "start_date"
                )
            )
            family_runs_self_paced = any(
                c.delivery_mode == DeliveryMode.SELF_PACED for c in cohort_rows
            )
            live_start_dates = tuple(
                sorted(
                    c.start_date
                    for c in cohort_rows
                    if c.visible
                    and c.delivery_mode == DeliveryMode.LIVE
                    and c.start_date is not None
                )
            )

        cohort_ids = list({p.cohort_id for p in placements if p.has_module_projects})
        projects_by_cohort: dict[int, list[Project]] = {cid: [] for cid in cohort_ids}
        if cohort_ids:
            for project in (
                Project.objects.filter(course_id__in=cohort_ids, shared_module_id=module.pk)
                .exclude(state=ProjectState.CLOSED.value)
                .select_related("course__course", "criteria_set")
                .order_by("submission_due_date", "pk")
            ):
                projects_by_cohort[project.course_id].append(project)

        live_non_open_cohort_ids = list(
            {
                p.cohort_id
                for p in placements
                if p.terminal_homework is not None
                and p.terminal_homework.state != HomeworkState.OPEN.value
                and p.cohort.delivery_mode == DeliveryMode.LIVE
                and not p.cohort.finished
                and p.cohort.start_date is not None
            }
        )
        deadlines = (
            cohort_last_deadlines(live_non_open_cohort_ids) if live_non_open_cohort_ids else {}
        )

        archive = next(
            (
                p
                for p in placements
                if p.terminal_homework is not None
                and p.terminal_homework.state == HomeworkState.SCORED.value
            ),
            None,
        )
        archive_hw_url = (
            f"/courses/{course.slug}/{archive.cohort.identifier}/homework/"
            f"{archive.terminal_homework.slug}?homework_view=classic"
            if archive is not None and archive.terminal_homework is not None
            else ""
        )

        return ModuleHomeworkPublicBundle(
            course=course,
            module=module,
            rail_modules=rail_modules,
            lessons=lessons,
            placements=placements,
            homeworks=homework_bundles,
            module_projects_by_cohort={
                cid: tuple(rows) for cid, rows in projects_by_cohort.items()
            },
            cohort_last_deadlines=deadlines,
            family_runs_self_paced=family_runs_self_paced,
            live_start_dates=live_start_dates,
            intro_step_url=module_homework_step_path(course, module, "intro"),
            review_step_url=module_homework_step_path(course, module, "review"),
            archive_placement=archive,
            archive_homework_url=archive_hw_url,
        )

    return cache_obj.get_or_compute(cache_key, compute)


def _signed_in_rows(
    questions: list[PublicQuestion],
    answers: dict[str, object],
    *,
    save_url: Callable[[str], str] | None,
    results: dict[str, QuestionResult] | None = None,
) -> list[QuestionRow]:
    rows = []
    for question in questions:
        value = answers.get(question.key, [] if question.kind == "checkbox" else "")
        if isinstance(value, list):
            selected = frozenset(str(item) for item in value)
            text = ""
        else:
            text = str(value or "")
            selected = frozenset({text}) if question.kind == "choice" and text else frozenset()
        rows.append(
            QuestionRow(
                question=question,
                value=text,
                selected=selected,
                result=(results or {}).get(question.key),
                save_url=save_url(question.key) if save_url else "",
            )
        )
    return rows


def _prepared_rows(
    question_meta: tuple[PreparedQuestionMeta, ...],
    answers: dict[str, object] | None,
    *,
    editable: bool,
    results: dict[str, QuestionResult] | None = None,
) -> list[QuestionRow]:
    rows: list[QuestionRow] = []
    for meta in question_meta:
        q = meta.question
        if answers is None:
            text = ""
            selected: frozenset[str] = frozenset()
        else:
            value = answers.get(q.key, [] if q.kind == "checkbox" else "")
            if isinstance(value, list):
                selected = frozenset(str(item) for item in value)
                text = ""
            else:
                text = str(value or "")
                selected = frozenset({text}) if q.kind == "choice" and text else frozenset()
        rows.append(
            QuestionRow(
                question=q,
                value=text,
                selected=selected,
                result=(results or {}).get(q.key) if results else None,
                save_url=meta.save_url if editable else "",
                prompt_html=meta.prompt_html,
                prompt_label=meta.prompt_label,
                lead_html=meta.lead_html,
                options_in_prompt=meta.options_in_prompt,
                closest_match_note=meta.closest_match_note,
            )
        )
    return rows


def _full_questions(homework: Homework) -> list[Question]:
    return list(Question.objects.filter(homework=homework).order_by("id"))


def _live_assignment(
    placement: CohortSharedModule,
    homework: Homework,
    questions: list[Question],
    submission: Any,
    enrollment: Any,
    answers: list[Any] | None = None,
) -> Assignment:
    if answers is None:
        answers = list(Answer.objects.filter(submission=submission)) if submission else []
    lip_cap = learning_in_public_cap(homework, learning_in_public_disabled(enrollment))
    state = build_state_assignment(
        course=placement.cohort,
        homework=homework,
        questions=questions,
        submission=submission,
        answers=answers,
        lip_cap=lip_cap,
    )
    return replace(state, context={"learning_in_public_cap": lip_cap})


def _draft_save_url(homework: Homework) -> Callable[[str], str]:
    return lambda key: reverse(
        "embedded_homework_answer",
        kwargs={"homework_id": homework.pk, "question_key": key},
    )


def _seed_values(assignment: Assignment) -> tuple[dict[str, object], dict[str, object]]:
    """The answers and final fields a new draft starts from."""

    validate_assignment(assignment)
    accepted = assignment.accepted_submission
    answers = accepted.answers if accepted is not None else assignment.existing_answers
    fields = accepted.final_fields if accepted is not None else assignment.existing_final_fields
    question_keys = {question.key for question in assignment.questions}
    field_keys = {final_field.key for final_field in assignment.final_fields}
    return (
        {key: value for key, value in answers.items() if key in question_keys},
        {key: value for key, value in fields.items() if key in field_keys},
    )


def _unsaved_draft(user: Any, assignment: Assignment) -> HomeworkDraft:
    answers, fields = _seed_values(assignment)
    # ``user_id`` rather than ``user=``: assigning a related instance asks the
    # router for a write database, which this read must never do.
    unsaved = HomeworkDraft(
        user_id=user.pk, assignment_key=assignment.key, answers=answers, final_fields=fields
    )
    HomeworkDraft.user.field.set_cached_value(unsaved, user)
    return unsaved


def draft_for_read(user: Any, assignment: Assignment) -> HomeworkDraft:
    """The learner's draft, or an unsaved one seeded as a new draft would be."""

    found = find_draft(user, assignment)
    if found is not None:
        return found
    return _unsaved_draft(user, assignment)


def _existing_draft(user: Any, key: str) -> HomeworkDraft | None:
    from core.request_cache import current_memo

    memo = current_memo()
    if memo is not None:
        sentinel = ("courses.module_homework.prefetched_draft", user.pk, key)
        if sentinel in memo:
            return memo[sentinel]
    return HomeworkDraft.objects.filter(user=user, assignment_key=key).first()


def draft_for_first_write(
    user: Any,
    assignment: Assignment,
    token: uuid.UUID,
    *,
    initial_answer: tuple[StepQuestion, str | list[str]] | None = None,
    assume_missing: bool = False,
) -> tuple[HomeworkDraft, bool]:
    """Seed a draft, folding a valid first autosave into the insert."""

    answers, fields = _seed_values(assignment)
    defaults: dict[str, Any] = {"answers": answers, "final_fields": fields, "token": token}
    if initial_answer is not None:
        question, answer = initial_answer
        try:
            _bounded({"answers": answers, "final_fields": fields})
            updated = draft_answers_with(answers, fields, question, answer)
        except ValidationError:
            # Keep the seed if validation fails. The normal save path will
            # report the error after checking the actual draft's token.
            pass
        else:
            defaults.update(answers=updated, revision=1)
    if assume_missing:
        try:
            savepoint = (
                transaction.atomic()
                if transaction.get_connection().in_atomic_block
                else contextlib.nullcontext()
            )
            with savepoint:
                draft = HomeworkDraft.objects.create(
                    user=user, assignment_key=assignment.key, **defaults
                )
            created = True
        except IntegrityError:
            draft = HomeworkDraft.objects.get(user=user, assignment_key=assignment.key)
            created = False
    else:
        draft, created = HomeworkDraft.objects.get_or_create(
            user=user, assignment_key=assignment.key, defaults=defaults
        )
    return draft, created and "revision" in defaults


def _posted_token(request: HttpRequest) -> uuid.UUID | None:
    try:
        return uuid.UUID(request.POST.get("draft_token", ""))
    except (TypeError, ValueError, AttributeError):
        return None


def _reader_draft(request: HttpRequest, assignment: Assignment) -> HomeworkDraft | DraftSnapshot:
    """A GET reads (and never writes) the draft; a form POST creates it if needed."""

    token = _posted_token(request) if request.method == "POST" else None
    if token is None:
        from courses.services.learner_state import learner_value_active

        if learner_value_active():
            from courses.services.learner_state import learner_drafts

            held = learner_drafts(request.user).get(assignment.key)
            if held is not None:
                return held
            # LearnerState holds all drafts of the user, so a missing key is
            # authoritative ("no saved draft") and needs no DB probe.
            return _unsaved_draft(request.user, assignment)
        return draft_for_read(request.user, assignment)
    draft = _existing_draft(request.user, assignment.key)
    if draft is None:
        draft, _ = draft_for_first_write(request.user, assignment, token)
    return draft


def _select_bundle_placement(
    bundle: ModuleHomeworkPublicBundle,
    enrollments: ReaderEnrollments,
) -> CohortSharedModule | None:
    if not bundle.placements:
        return None
    if enrollments.by_cohort:
        live_ids = {
            cohort_id
            for cohort_id, enrollment in enrollments.by_cohort.items()
            if enrollment.course.delivery_mode == DeliveryMode.LIVE
        }
        if live_ids:
            for placement in bundle.placements:
                hw = placement.terminal_homework
                if (
                    placement.cohort_id in live_ids
                    and placement.cohort.delivery_mode == DeliveryMode.LIVE
                    and hw is not None
                    and hw.state == HomeworkState.OPEN.value
                ):
                    return placement
    return bundle.placements[0]


def _reader_is_self_paced_only_from_bundle(
    user: Any,
    cohort: Cohort,
    bundle: ModuleHomeworkPublicBundle,
    enrollments: ReaderEnrollments,
) -> bool:
    """Match ``bool(practice_notice(user, cohort))`` without Redis or ``next_live_cohort`` SQL."""

    if not getattr(user, "is_authenticated", False) or getattr(user, "is_staff", False):
        return False
    if cohort.delivery_mode == DeliveryMode.SELF_PACED:
        return True
    if not bundle.family_runs_self_paced:
        return False
    if cohort.pk in enrollments.by_cohort:
        return False
    from courses.services.learner_state import (
        learner_enrollments,
        learner_registrations,
        learner_value_active,
    )

    if learner_value_active():
        all_enrollments: Any = learner_enrollments(user)
        registrations: Any = learner_registrations(user)
    else:
        from courses.services.viewer_state import viewer_enrollments, viewer_registrations

        all_enrollments = viewer_enrollments(user)
        registrations = viewer_registrations(user)
    if any(r.course_id == cohort.pk for r in registrations):
        return False
    family_id = cohort.course_id
    return any(
        e.course.course_id == family_id and e.course.delivery_mode == DeliveryMode.SELF_PACED
        for e in all_enrollments
    )


def _answer_mode_from_bundle(
    user: Any,
    cohort: Cohort,
    homework: Homework,
    bundle: ModuleHomeworkPublicBundle,
    enrollments: ReaderEnrollments,
    *,
    submission: Any | None,
    wall_blocked: bool,
) -> str:
    if not getattr(user, "is_authenticated", False):
        return PUBLIC
    is_open = homework_accepting_submissions(homework)
    if not is_open:
        return SUBMITTED if submission is not None else PRACTICE
    if cohort.delivery_mode != DeliveryMode.LIVE:
        return PRACTICE
    if _reader_is_self_paced_only_from_bundle(user, cohort, bundle, enrollments):
        return PRACTICE
    return BLOCKED if wall_blocked else LIVE


def _embedded_homework_from_bundle(
    request: HttpRequest,
    bundle: ModuleHomeworkPublicBundle,
    *,
    enrollments: ReaderEnrollments | None = None,
) -> tuple[EmbeddedHomework, ModuleHomeworkItemBundle] | None:
    user = request.user
    course = bundle.course
    module = bundle.module
    if enrollments is None:
        enrollments = reader_enrollments(user, course)
    placement = _select_bundle_placement(bundle, enrollments)
    if placement is None or placement.terminal_homework is None:
        return None
    homework = placement.terminal_homework
    item = bundle.homeworks[homework.pk]
    if not user.is_authenticated:
        found = EmbeddedHomework(
            course=course,
            module=module,
            placement=placement,
            mode=PUBLIC,
            rows=_prepared_rows(item.question_meta, None, editable=False),
            sections=item.sections,
        )
        return found, item

    from courses.services.learner_state import learner_value_active

    submission: Any = None
    if learner_value_active():
        from courses.services.learner_state import learner_submissions

        submission = learner_submissions(user).get(homework.pk)
    else:
        submission = Submission.objects.filter(homework=homework, student=user).first()

    mode = _answer_mode_from_bundle(
        user,
        placement.cohort,
        homework,
        bundle,
        enrollments,
        submission=submission,
        wall_blocked=registration_wall_blocks_user(placement.cohort, user),
    )
    found = EmbeddedHomework(
        course=course,
        module=module,
        placement=placement,
        mode=mode,
        rows=[],
        submission=submission,
        sections=item.sections,
        enrollment=enrollments.by_cohort.get(placement.cohort_id),
    )
    if mode == PRACTICE:
        assignment = item.practice_assignment
        draft = _reader_draft(request, assignment)
        found.assignment = assignment
        found.draft = draft
        found.rows = _prepared_rows(item.question_meta, dict(draft.answers), editable=True)
    elif mode in {LIVE, SUBMITTED}:
        full = list(item.full_questions)
        submission_answers: list[Any] = []
        if learner_value_active() and submission is not None:
            from courses.services.learner_state import learner_answers

            submission_answers = list(learner_answers(user).get(submission.pk, ()))
        else:
            submission_answers = (
                list(Answer.objects.filter(submission=submission)) if submission else []
            )
        assignment = _live_assignment(
            placement, homework, full, submission, found.enrollment, submission_answers
        )
        found.full_questions = full
        found.answers = submission_answers
        found.assignment = assignment
        if mode == LIVE:
            draft = _reader_draft(request, assignment)
            found.draft = draft
            answers = dict(draft.answers)
            fields = dict(draft.final_fields)
            found.rows = _prepared_rows(item.question_meta, answers, editable=True)
        else:
            answers = dict(assignment.existing_answers)
            fields = dict(assignment.existing_final_fields)
            results = None
            if homework.is_scored() and submission is not None:
                by_question = {answer.question_id: answer for answer in submission_answers}
                results = {
                    pub_q.key: question_result(row_question, by_question.get(row_question.pk))
                    for pub_q, row_question in zip(item.public_questions, full, strict=True)
                }
            found.rows = _prepared_rows(
                item.question_meta, answers, editable=False, results=results
            )
        found.final_fields = [
            {"field": final_field, "value": fields.get(final_field.key, "")}
            for final_field in assignment.final_fields
        ]
        context = assignment.context if isinstance(assignment.context, dict) else {}
        if context.get("learning_in_public_cap"):
            found.learning_in_public = {
                "cap": context["learning_in_public_cap"],
                "value": answers.get(LEARNING_IN_PUBLIC_KEY, ""),
                "save_url": item.lip_save_url if mode == LIVE else "",
            }
    else:
        found.rows = _prepared_rows(item.question_meta, None, editable=False)
    return found, item


def embedded_homework(
    request: HttpRequest,
    course: Course,
    module: SharedModule,
    *,
    enrich: bool = True,
    enrollments: ReaderEnrollments | None = None,
) -> EmbeddedHomework | None:
    """Resolve the reader's homework for ``module``; ``None`` when there is none."""

    found = _embedded_homework(request, course, module, enrollments=enrollments)
    if found is None:
        return None
    if not enrich:
        return found
    found.sections = homework_sections(
        found.homework, questions=[row.question for row in found.rows]
    )
    for row in found.rows:
        row.prompt_html = found.sections.prompts.get(row.question.key, "")
        row.prompt_label = found.sections.labels.get(row.question.key, "")
        row.lead_html = found.sections.leads.get(row.question.key, "")
        row.options_in_prompt = bool(row.prompt_html) and all(
            escape(option.label) in row.prompt_html for option in row.question.options
        )
        row.closest_match_note = (
            CLOSEST_MATCH_NOTE if is_closest_match_question(row.question) else ""
        )
    return found


def _embedded_homework(
    request: HttpRequest,
    course: Course,
    module: SharedModule,
    *,
    enrollments: ReaderEnrollments | None = None,
) -> EmbeddedHomework | None:
    user = request.user
    if enrollments is None:
        enrollments = reader_enrollments(user, course)
    placement = module_homework_placement(course, module, enrollments)
    if placement is None:
        return None
    homework = placement.terminal_homework
    assert homework is not None
    cohort = placement.cohort
    if cohort.course_id == course.pk:
        cohort.course = course
    if homework.course_id == cohort.pk:
        homework.course = cohort
    questions = public_questions(homework)
    if not user.is_authenticated:
        return EmbeddedHomework(
            course=course,
            module=module,
            placement=placement,
            mode=PUBLIC,
            rows=[QuestionRow(question=question) for question in questions],
        )
    from courses.services.learner_state import learner_value_active

    submission: Any = None
    if learner_value_active():
        from courses.services.learner_state import learner_submissions

        submission = learner_submissions(user).get(homework.pk)
    else:
        submission = Submission.objects.filter(homework=homework, student=user).first()
    mode = answer_mode(
        user,
        placement.cohort,
        homework,
        enrollments,
        submission=submission,
        wall_blocked=registration_wall_blocks_user(placement.cohort, user),
    )
    found = EmbeddedHomework(
        course=course,
        module=module,
        placement=placement,
        mode=mode,
        rows=[QuestionRow(question=question) for question in questions],
        submission=submission,
        enrollment=enrollments.by_cohort.get(placement.cohort_id),
    )
    if mode == PRACTICE:
        assignment = practice_assignment(module, questions)
        draft = _reader_draft(request, assignment)
        found.assignment = assignment
        found.draft = draft
        found.rows = _signed_in_rows(
            questions, dict(draft.answers), save_url=_draft_save_url(homework)
        )
    elif mode in {LIVE, SUBMITTED}:
        full = _full_questions(homework)
        submission_answers: list[Any] = []
        if learner_value_active() and submission is not None:
            from courses.services.learner_state import learner_answers

            submission_answers = list(learner_answers(user).get(submission.pk, ()))
        else:
            submission_answers = (
                list(Answer.objects.filter(submission=submission)) if submission else []
            )
        assignment = _live_assignment(
            placement, homework, full, submission, found.enrollment, submission_answers
        )
        found.full_questions = full
        found.answers = submission_answers
        found.assignment = assignment
        if mode == LIVE:
            draft = _reader_draft(request, assignment)
            found.draft = draft
            answers = dict(draft.answers)
            fields = dict(draft.final_fields)
            found.rows = _signed_in_rows(questions, answers, save_url=_draft_save_url(homework))
        else:
            answers = dict(assignment.existing_answers)
            fields = dict(assignment.existing_final_fields)
            results = None
            if homework.is_scored() and submission is not None:
                by_question = {answer.question_id: answer for answer in submission_answers}
                results = {
                    row.key: question_result(row_question, by_question.get(row_question.pk))
                    for row, row_question in zip(questions, full, strict=True)
                }
            found.rows = _signed_in_rows(questions, answers, save_url=None, results=results)
        found.final_fields = [
            {"field": final_field, "value": fields.get(final_field.key, "")}
            for final_field in assignment.final_fields
        ]
        context = assignment.context if isinstance(assignment.context, dict) else {}
        if context.get("learning_in_public_cap"):
            found.learning_in_public = {
                "cap": context["learning_in_public_cap"],
                "value": answers.get(LEARNING_IN_PUBLIC_KEY, ""),
                "save_url": (
                    _draft_save_url(homework)(LEARNING_IN_PUBLIC_KEY) if mode == LIVE else ""
                ),
            }
    return found


def dispatch_module_homework_step(
    request: HttpRequest, course_slug: str, segment: str, homework_step: str
) -> HttpResponse | None:
    """Answer ``<family>/<segment>/homework/<step>`` when ``segment`` is a shared module."""

    if request.method == "POST":
        from courses.views.shared_course import _course_or_404, _published_module

        if _published_module(_course_or_404(course_slug), segment) is None:
            return None
        request.cache_view_override = "courses.views.module_homework.module_homework_view"  # type: ignore[attr-defined]
        return module_homework_view(
            request, course_slug=course_slug, module_slug=segment, homework_step=homework_step
        )

    try:
        bundle = _module_homework_bundle(course_slug, segment, user=request.user)
    except Http404:
        return None
    # The registry classifies the page rendered, not the dispatcher.
    request.cache_view_override = "courses.views.module_homework.module_homework_view"  # type: ignore[attr-defined]
    return _render_module_homework_get(request, bundle, homework_step=homework_step)


def _answered_on_cohort_page(course: Course, found: EmbeddedHomework) -> bool:
    """A running cohort's open homework on a course that answers on the cohort page."""

    return not embedded_homework_enabled(course) and found.mode in {LIVE, BLOCKED}


def _practice_context(
    found: EmbeddedHomework,
    bundle: ModuleHomeworkPublicBundle | None = None,
) -> dict[str, object]:
    if found.mode != PRACTICE:
        return {}
    if bundle is not None:
        today = timezone.localdate()
        start = next((d for d in bundle.live_start_dates if d > today), None)
        archive = bundle.archive_placement
        return {
            "next_cohort_start": start,
            "archive_cohort": archive.cohort if archive else None,
            "archive_homework": archive.terminal_homework if archive else None,
            "archive_homework_url": bundle.archive_homework_url,
        }
    archive = shared_public_value(
        "homework-archive-placement",
        lambda: archive_placement(found.module),
        parts=(found.module.pk,),
        ttl=CONTENT_VALUE_TTL_SECONDS,
    )
    today = timezone.localdate()
    start = shared_public_value(
        "next-cohort-start",
        lambda: next_cohort_start(found.course),
        parts=(found.course.pk,),
        bucket=today.isoformat(),
        ttl=CONTENT_VALUE_TTL_SECONDS,
    )
    archive_hw_url = (
        f"/courses/{found.course.slug}/{archive.cohort.identifier}/homework/"
        f"{archive.terminal_homework.slug}?homework_view=classic"
        if archive is not None and archive.terminal_homework is not None
        else ""
    )
    return {
        "next_cohort_start": start,
        "archive_cohort": archive.cohort if archive else None,
        "archive_homework": archive.terminal_homework if archive else None,
        "archive_homework_url": archive_hw_url,
    }


def embedded_questions_context(
    found: EmbeddedHomework,
    rows: list[QuestionRow] | None = None,
    *,
    bundle: ModuleHomeworkPublicBundle | None = None,
) -> dict[str, object]:
    """The template context of the shared questions partial."""

    target_rows = found.rows if rows is None else rows
    return {
        "embedded": found,
        "embedded_rows": target_rows,
        "embedded_mode": found.mode,
        "embedded_editable": found.editable,
        "embedded_draft": found.draft,
        "embedded_answered": sum(1 for row in target_rows if row.value or row.selected),
        "embedded_homework_url": module_homework_path(found.course, found.module),
        **_practice_context(found, bundle=bundle),
    }


def _build_steps(
    found: EmbeddedHomework,
    *,
    bundle: ModuleHomeworkPublicBundle | None = None,
    item: ModuleHomeworkItemBundle | None = None,
) -> list[HomeworkStep]:
    """Ordered subparts for a module homework: intro (when present), each question, review."""

    steps: list[HomeworkStep] = []
    if found.sections.intro_html.strip():
        steps.append(
            HomeworkStep(
                key="intro",
                title="Introduction",
                url=(
                    bundle.intro_step_url
                    if bundle is not None
                    else module_homework_step_path(found.course, found.module, "intro")
                ),
                kind="intro",
            )
        )
    step_urls = (
        {meta.question.key: meta.step_url for meta in item.question_meta}
        if item is not None
        else {}
    )
    for row in found.rows:
        done = found.mode not in {PUBLIC, BLOCKED} and bool(row.value or row.selected)
        steps.append(
            HomeworkStep(
                key=row.question.key,
                title=row.prompt_label or f"Question {row.question.number}",
                url=(
                    step_urls[row.question.key]
                    if row.question.key in step_urls
                    else module_homework_step_path(found.course, found.module, row.question.key)
                ),
                kind="question",
                done=done,
                row=row,
            )
        )
    steps.append(
        HomeworkStep(
            key="review",
            title="Review & submit" if found.mode == LIVE else "Review",
            url=(
                bundle.review_step_url
                if bundle is not None
                else module_homework_step_path(found.course, found.module, "review")
            ),
            kind="review",
        )
    )
    return steps


def _default_step_key(found: EmbeddedHomework, steps: list[HomeworkStep]) -> str:
    """The step shown on the bare ``/courses/<course>/<module>/homework`` URL."""

    if found.mode == SUBMITTED:
        return "review"
    if found.mode in {LIVE, PRACTICE}:
        if found.submission is not None:
            return "review"
        if found.draft is not None and found.draft.pk is not None:
            for step in steps:
                if step.kind == "question" and not step.done:
                    return step.key
            return "review"
    return steps[0].key


def _row_answer_display(row: QuestionRow) -> str:
    if row.question.kind in {"choice", "checkbox"}:
        labels = [option.label for option in row.question.options if option.key in row.selected]
        return ", ".join(labels)
    return row.value.strip()


def _review_rows(
    found: EmbeddedHomework,
    step_urls: dict[str, str] | None = None,
) -> list[dict[str, object]]:
    return [
        {
            "key": row.question.key,
            "title": row.prompt_label or f"Question {row.question.number}",
            "url": (
                step_urls[row.question.key]
                if step_urls and row.question.key in step_urls
                else module_homework_step_path(found.course, found.module, row.question.key)
            ),
            "answer": _row_answer_display(row),
            "answered": bool(row.value or row.selected),
            "result": row.result,
        }
        for row in found.rows
    ]


def _bundle_homework_is_live(
    bundle: ModuleHomeworkPublicBundle,
    cohort: Cohort,
    homework: Homework,
) -> bool:
    if homework.state == HomeworkState.OPEN.value:
        return True
    if cohort.delivery_mode != DeliveryMode.LIVE or cohort.finished:
        return False
    today = timezone.localdate()
    if cohort.start_date is None or cohort.start_date > today:
        return False
    if cohort.pk in bundle.cohort_last_deadlines:
        return live_cohort_is_running(cohort, today, bundle.cohort_last_deadlines[cohort.pk])
    return homework_is_live(cohort, homework)


def _render_module_homework_get(
    request: HttpRequest,
    bundle: ModuleHomeworkPublicBundle,
    *,
    homework_step: str | None = None,
) -> HttpResponse:
    course = bundle.course
    module = bundle.module
    if request.user.is_authenticated:
        request.private_response_required = True  # type: ignore[attr-defined]
    resolved = _embedded_homework_from_bundle(request, bundle)
    if resolved is None:
        raise Http404("This module sets no homework.")
    found, item = resolved
    if _answered_on_cohort_page(course, found):
        return redirect(
            f"/courses/{course.slug}/{found.cohort.identifier}/homework/{found.homework.slug}"
        )

    steps = _build_steps(found, bundle=bundle, item=item)
    step_by_key = {step.key: step for step in steps}
    if homework_step is not None:
        if homework_step not in step_by_key:
            default_key = _default_step_key(found, steps)
            return redirect(step_by_key[default_key].url)
        active_key = homework_step
    else:
        active_key = _default_step_key(found, steps)

    resolved_steps = [replace(step, current=(step.key == active_key)) for step in steps]
    active_index = next(i for i, step in enumerate(resolved_steps) if step.current)
    active_step = resolved_steps[active_index]
    previous_step = resolved_steps[active_index - 1] if active_index > 0 else None
    next_step = resolved_steps[active_index + 1] if active_index + 1 < len(resolved_steps) else None

    lessons = list(bundle.lessons)
    canonical_path = module_homework_path(course, module)
    canonical_url = f"https://datatalks.club{canonical_path}"
    request._resolved_canonical_url = canonical_url  # type: ignore[attr-defined]
    homework = found.homework
    previous_lesson = lessons[-1] if lessons else None
    self_paced = not _bundle_homework_is_live(bundle, found.cohort, homework)
    if not self_paced:
        prime_module_rail_attempts(
            request,
            found.cohort,
            bundle.module_projects_by_cohort.get(found.cohort.pk, ()),
        )

    submission_recorded_message = ""
    if found.mode == LIVE and found.submission is not None:
        saved_at = found.submission.submitted_at
        if saved_at is not None:
            from accounts.services.timezones import format_user_datetime

            stamp = format_user_datetime(saved_at, request)
            submission_recorded_message = (
                f"Last saved {stamp}. You can update your answers until the deadline."
            )
        else:
            submission_recorded_message = (
                "Your submitted answers are loaded below. You can update them until the deadline."
            )

    step_urls = (
        {meta.question.key: meta.step_url for meta in item.question_meta}
        if active_step.kind == "review"
        else None
    )
    return render(
        request,
        "courses/module_homework.html",
        {
            "course_family": course,
            "course_family_url": f"/courses/{course.slug}",
            "module": module,
            "lessons": lessons,
            "rail": build_rail_from_modules(
                request.user,
                module,
                bundle.rail_modules,
                course_slug=course.slug,
            ),
            "rail_cohort": found.cohort,
            "rail_homework": homework,
            "current_homework": homework,
            "rail_homework_steps": resolved_steps,
            "homework_steps": resolved_steps,
            "active_step": active_step,
            "active_step_index": active_index + 1,
            "previous_step": previous_step,
            "next_step": next_step,
            "active_rows": [active_step.row] if active_step.row is not None else [],
            "review_rows": _review_rows(found, step_urls) if active_step.kind == "review" else [],
            "rail_homework_state": None,
            "rail_self_paced": self_paced,
            "homework": homework,
            "homework_github_url": item.github_url,
            "submission_recorded_message": submission_recorded_message,
            "module_url": f"/courses/{course.slug}/{module.slug}",
            "previous_lesson": previous_lesson,
            "previous_lesson_title": previous_lesson.title if previous_lesson else "",
            "previous_lesson_url": (
                f"/courses/{course.slug}/{module.slug}/{previous_lesson.slug}"
                if previous_lesson
                else ""
            ),
            "cohort_homework_url": (
                f"/courses/{course.slug}/{found.cohort.identifier}/homework/{homework.slug}"
                + "?homework_view=classic"
            ),
            "canonical_url": canonical_url,
            "final_fields": found.final_fields,
            "learning_in_public": found.learning_in_public,
            "submission": found.submission,
            **embedded_questions_context(found, bundle=bundle),
        },
    )


def _module_for_post(course_slug: str, module_slug: str) -> tuple[Course, SharedModule]:
    # The form needs these two rows, so avoid deserializing a render bundle or
    # probing two public caches on a miss.
    module = (
        SharedModule.objects.filter(
            curriculum__course__slug=course_slug,
            curriculum__course__visible=True,
            slug=module_slug,
            published=True,
        )
        .select_related("curriculum__course")
        .defer(*RAIL_MODULE_DEFERRED_FIELDS)
        .first()
    )
    if module is None:
        raise Http404(f"No published module named {module_slug!r}.")
    return module.curriculum.course, module


def module_homework_view(
    request: HttpRequest,
    course_slug: str,
    module_slug: str,
    homework_step: str | None = None,
) -> HttpResponse:
    if request.method != "POST":
        bundle = _module_homework_bundle(course_slug, module_slug, user=request.user)
        return _render_module_homework_get(request, bundle, homework_step=homework_step)

    course, module = _module_for_post(course_slug, module_slug)
    if request.user.is_authenticated:
        request.private_response_required = True  # type: ignore[attr-defined]
    with coalesce_learner_invalidation():
        found = _module_homework_for_write(request, course, module)
        if found is None:
            raise Http404("This module sets no homework.")
        if _answered_on_cohort_page(course, found):
            return redirect(
                "cohort_homework", course.slug, found.cohort.identifier, found.homework.slug
            )
        if found.mode == LIVE and _post_intent(request) == "submit" and _is_postgresql():
            return _submit_postgresql(request, found)
        return _submit(request, found)


def _write_answer_mode(
    user: Any,
    placement: CohortSharedModule,
    homework: Homework,
    enrollments: ReaderEnrollments,
) -> str:
    if not user.is_authenticated:
        return PUBLIC
    if not homework_accepting_submissions(homework):
        return (
            SUBMITTED
            if Submission.objects.filter(homework=homework, student=user).exists()
            else PRACTICE
        )
    cohort = placement.cohort
    if cohort.delivery_mode != DeliveryMode.LIVE:
        return PRACTICE
    if not user.is_staff and cohort.pk not in enrollments.by_cohort and enrollments.self_paced:
        from courses.services.viewer_state import viewer_registrations

        if not any(row.course_id == cohort.pk for row in viewer_registrations(user)):
            return PRACTICE
    return BLOCKED if registration_wall_blocks_user(cohort, user) else LIVE


def _seed_live_draft(
    user: Any,
    placement: CohortSharedModule,
    homework: Homework,
    questions: list[Question],
    enrollment: Any,
    token: uuid.UUID,
    *,
    initial_answer: tuple[StepQuestion, str | list[str]] | None = None,
    assume_missing: bool = False,
    submission: Any = None,
    submission_loaded: bool = False,
    answers: list[Any] | None = None,
) -> tuple[HomeworkDraft, bool]:
    if not submission_loaded:
        submission = Submission.objects.filter(homework=homework, student=user).first()
    seed = _live_assignment(placement, homework, questions, submission, enrollment, answers=answers)
    return draft_for_first_write(
        user,
        seed,
        token,
        initial_answer=initial_answer,
        assume_missing=assume_missing,
    )


def _module_homework_for_write(
    request: HttpRequest, course: Course, module: SharedModule
) -> EmbeddedHomework | None:
    user = request.user
    enrollments = reader_enrollments(user, course)
    placement = module_homework_write_placement(module, enrollments)
    if placement is None:
        return None
    homework = placement.terminal_homework
    assert homework is not None
    cohort = placement.cohort
    if cohort.course_id == course.pk:
        cohort.course = course
    if homework.course_id == cohort.pk:
        homework.course = cohort
    enrollment = enrollments.by_cohort.get(placement.cohort_id)
    mode = _write_answer_mode(user, placement, homework, enrollments)
    found = EmbeddedHomework(
        course=course,
        module=module,
        placement=placement,
        mode=mode,
        rows=[],
        enrollment=enrollment,
    )
    if mode not in EDITABLE_MODES or _answered_on_cohort_page(course, found):
        return found
    if mode == PRACTICE:
        found.assignment = practice_assignment(module, public_questions(homework))
        found.draft = _reader_draft(request, found.assignment)
        return found

    full = _full_questions(homework)
    found.full_questions = full
    if _post_intent(request) == "submit" and _is_postgresql():
        return found
    assignment = _live_assignment(placement, homework, full, None, enrollment)
    token = _posted_token(request)
    draft = _existing_draft(user, assignment.key) if token is not None else None
    if draft is None:
        if token is None:
            draft = _unsaved_draft(user, assignment)
        elif _post_intent(request) == "submit":
            # Defer the first INSERT until _save_posted so an unseeded submit
            # creates and populates the draft in one statement instead of
            # INSERT + UPDATE.
            draft = HomeworkDraft(
                user=user,
                assignment_key=assignment.key,
                token=token,
                revision=0,
                answers=dict(assignment.existing_answers),
                final_fields=dict(assignment.existing_final_fields),
            )
        else:
            draft, _ = _seed_live_draft(
                user,
                placement,
                homework,
                full,
                enrollment,
                token,
                assume_missing=True,
            )
    found.assignment = assignment
    found.draft = draft
    found.full_questions = full
    return found


def _return_path(request: HttpRequest, fallback: str) -> str:
    target = request.POST.get("next", "")
    if target and url_has_allowed_host_and_scheme(
        target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return target
    return fallback


def _assignment_has_public_links(assignment: Assignment) -> bool:
    return isinstance(assignment.context, dict) and bool(
        assignment.context.get("learning_in_public_cap")
    )


def _save_posted(
    request: HttpRequest,
    assignment: Assignment,
    draft: HomeworkDraft,
    *,
    bump_learner: bool = True,
    persist: bool = True,
) -> HomeworkDraft:
    posted_answers: dict[str, str | list[str]] = {}
    questions = assignment.questions
    if _assignment_has_public_links(assignment):
        questions = questions[:-1]
    for question in questions:
        if f"present-{question.key}" in request.POST:
            name = f"answer-{question.key}"
            posted_answers[question.key] = (
                [value for value in request.POST.getlist(name) if value]
                if question.type == "checkbox"
                else request.POST.get(name, "")
            )
    if len(questions) < len(assignment.questions) and LEARNING_IN_PUBLIC_KEY in request.POST:
        posted_answers[LEARNING_IN_PUBLIC_KEY] = request.POST[LEARNING_IN_PUBLIC_KEY]
    final_fields = assignment.final_fields
    posted_fields = (
        {item.key: request.POST[item.key].strip() for item in final_fields}
        if final_fields and all(item.key in request.POST for item in final_fields)
        else None
    )
    return save_draft_form(
        request.user,
        assignment,
        draft,
        posted_answers=posted_answers,
        posted_fields=posted_fields,
        bump_learner=bump_learner,
        persist=persist,
    )


def _changed_elsewhere(request: HttpRequest, destination: str) -> HttpResponse:
    messages.error(
        request,
        "Your answers changed in another tab. Check them and save again.",
        extra_tags="homework",
    )
    return redirect(destination)


def _validate_submission_draft(assignment: Assignment, draft: HomeworkDraft) -> None:
    questions = {question.key: question for question in assignment.questions}
    if set(draft.answers) - questions.keys():
        raise ValidationError("An answer no longer belongs to this homework.")
    for key, answer in draft.answers.items():
        validate_answer(questions[key], answer)
    fields = {field.key: field for field in assignment.final_fields}
    if set(draft.final_fields) - fields.keys():
        raise ValidationError("A field no longer belongs to this homework.")
    for key, final_field in fields.items():
        validate_final_field(final_field, draft.final_fields.get(key, ""), require=True)


def _submit_embedded_draft(
    request: HttpRequest,
    assignment: Assignment,
    adapter: DtcHomeworkStepsAdapter,
    draft: HomeworkDraft,
    *,
    original_revision: int,
    original_token: uuid.UUID,
) -> Any:
    """Validate and submit ``draft`` in one transaction without throwaway draft writes."""

    with transaction.atomic():
        if draft.pk is not None:
            deleted, _ = HomeworkDraft.objects.filter(
                pk=draft.pk,
                revision=original_revision,
                token=original_token,
            ).delete()
            if not deleted:
                raise DraftConflict
        eligibility = adapter.eligibility(request, assignment)
        if not eligibility.read or not eligibility.submit or assignment.availability != "open":
            raise ValidationError(eligibility.reason or "Homework is closed.")
        _validate_submission_draft(assignment, draft)
        result = adapter.submit(request, assignment, dict(draft.answers), dict(draft.final_fields))
        if result is None:
            raise ValidationError("Submission was not accepted.")
        return result


def _post_intent(request: HttpRequest) -> str:
    return request.POST.get(
        "intent", "save" if request.POST.get("next_step", "").strip() else "submit"
    )


def _module_submission_answers(
    submission: Submission, questions: list[Question], draft: HomeworkDraft
) -> list[Answer]:
    answers = []
    for question in questions:
        value = draft.answers.get(question_key(question), "")
        if question.has_choice_answers():
            selected = value if isinstance(value, list) else [value]
            indices = {
                option_key(question, i): str(i)
                for i in range(1, len(question.get_possible_answers()) + 1)
            }
            value = ",".join(indices[key] for key in selected if key in indices)
        answers.append(Answer(submission=submission, question=question, answer_text=value.strip()))
    return answers


def _keep_failed_draft(draft: HomeworkDraft, original_revision: int) -> None:
    if draft.revision == original_revision:
        return
    if draft.pk is None:
        with transaction.atomic():
            draft.save(force_insert=True)
    else:
        saved = HomeworkDraft.objects.filter(
            pk=draft.pk, revision=original_revision, token=draft.token
        ).update(
            answers=draft.answers,
            final_fields=draft.final_fields,
            revision=draft.revision,
            saved_at=draft.saved_at,
        )
        if not saved:
            raise DraftConflict


def _submit_postgresql(request: HttpRequest, found: EmbeddedHomework) -> HttpResponse:
    page = module_homework_path(found.course, found.module)
    token = _posted_token(request)
    if token is None:
        return _changed_elsewhere(request, page)
    questions = found.full_questions
    assert questions is not None
    for _ in range(2):
        draft = None
        original_revision = 0
        try:
            with transaction.atomic():
                lock_module_homework(found.homework.pk)
                homework, inputs = load_module_submission_inputs(found.homework, request.user)
                if (
                    homework is None
                    or inputs is None
                    or homework.course.delivery_mode != DeliveryMode.LIVE
                    or not homework_accepting_submissions(homework)
                ):
                    raise ValidationError("This homework is not open for submissions.")
                if not inputs.wall_clear:
                    raise ValidationError("Registration approval is required.")
                found.placement.cohort = homework.course
                assignment = _live_assignment(
                    found.placement, homework, questions, None, inputs.enrollment
                )
                draft = inputs.draft
                if draft is None:
                    draft = _unsaved_draft(request.user, assignment)
                    draft.token = token
                original_revision = draft.revision
                if request.POST.get("draft_token") != str(draft.token):
                    raise DraftConflict
                draft_version = (
                    (draft.pk, original_revision, draft.token) if draft.pk is not None else None
                )
                _save_posted(request, assignment, draft, persist=False)
                _validate_submission_draft(assignment, draft)
                submission = inputs.submission
                links = None
                if _assignment_has_public_links(assignment):
                    links = learning_in_public_links_from_answer(
                        draft.answers.get(LEARNING_IN_PUBLIC_KEY, "")
                    )
                elif homework.learning_in_public_cap > 0:
                    links = submission.learning_in_public_links or []
                apply_module_submission_fields(
                    homework, submission, draft.final_fields, links, inputs.used_links
                )
                if not homework_accepting_submissions(homework):
                    raise ValidationError("This homework is not open for submissions.")
                persist_module_submission(
                    inputs,
                    _module_submission_answers(submission, questions, draft),
                    draft_version,
                    build_homework_update_url(request, homework.course, homework)
                    if getattr(request.user, "email", "")
                    else "",
                )
        except EnrollmentRace:
            # The next snapshot sees the winner's enrollment. Revalidate
            # against its settings before attempting any write again.
            continue
        except DraftConflict:
            bump_learner_state(user_ids=[request.user.pk])
            return _changed_elsewhere(request, page)
        except ValidationError as error:
            if draft is not None:
                try:
                    _keep_failed_draft(draft, original_revision)
                except (DraftConflict, IntegrityError):
                    bump_learner_state(user_ids=[request.user.pk])
                    return _changed_elsewhere(request, page)
                bump_learner_state(user_ids=[request.user.pk])
            for message in error.messages:
                messages.error(request, message, extra_tags="homework")
            return redirect(page)
        record_event(
            "homework.submitted",
            request=request,
            properties={
                "course_slug": homework.course.slug,
                "homework_slug": homework.slug,
                "homework_id": homework.pk,
                "submission_id": submission.pk,
                "enrollment_id": submission.enrollment_id,
                "is_update": inputs.is_update,
                "question_count": len(questions),
            },
        )
        messages.success(
            request,
            "Saved. You can update it at any point before the deadline.",
            extra_tags="homework",
        )
        return redirect(page)
    return _changed_elsewhere(request, page)


def _submit(
    request: HttpRequest,
    found: EmbeddedHomework,
) -> HttpResponse:
    """Save the posted answers; with ``intent=submit``, then submit the draft once."""

    page = module_homework_path(found.course, found.module)
    next_step = request.POST.get("next_step", "").strip()
    intent = _post_intent(request)
    if found.mode == BLOCKED:
        raise PermissionDenied("Registration approval is required before submitting.")
    if (
        found.mode not in EDITABLE_MODES
        or not isinstance(found.draft, HomeworkDraft)
        or found.assignment is None
    ):
        messages.error(request, "This homework is not open for submissions.", extra_tags="homework")
        return redirect(page)
    if intent == "submit" and found.mode != LIVE:
        messages.error(
            request, "Practice answers are saved, never submitted.", extra_tags="homework"
        )
        return redirect(page)
    if request.POST.get("draft_token", "") != str(found.draft.token):
        return _changed_elsewhere(request, page)
    original_revision = found.draft.revision
    original_token = found.draft.token
    try:
        draft = _save_posted(
            request,
            found.assignment,
            found.draft,
            bump_learner=intent != "submit" and not _is_postgresql(),
            persist=(intent != "submit"),
        )
        if intent != "submit":
            if _is_postgresql() and draft.revision != original_revision:
                # A module draft is keyed by account, so the email stamp
                # does not need to turn over on every save.
                bump_learner_state(user_ids=[request.user.pk])
            questions = found.assignment.questions
            if _assignment_has_public_links(found.assignment):
                questions = questions[:-1]
            valid_keys = {"intro", "review"} | {item.key for item in questions}
            if next_step and next_step in valid_keys:
                return redirect(module_homework_step_path(found.course, found.module, next_step))
            messages.success(request, "Your answers are saved.", extra_tags="homework")
            return redirect(_return_path(request, page))
        adapter = DtcHomeworkStepsAdapter(
            found.cohort,
            found.homework,
            found.full_questions or _full_questions(found.homework),
            enrollment=found.enrollment if isinstance(found.enrollment, Enrollment) else None,
        )
        with coalesce_learner_invalidation():
            result = _submit_embedded_draft(
                request,
                found.assignment,
                adapter,
                draft,
                original_revision=original_revision,
                original_token=original_token,
            )
    except DraftConflict:
        if intent == "submit":
            bump_learner_for_user(request.user)
        return _changed_elsewhere(request, page)
    except ValidationError as error:
        if intent == "submit":
            if found.draft.revision != original_revision:
                if found.draft.pk is None:
                    found.draft.saved_at = found.draft.saved_at or timezone.now()
                    found.draft.save()
                else:
                    HomeworkDraft.objects.filter(
                        pk=found.draft.pk, revision=original_revision, token=original_token
                    ).update(
                        answers=found.draft.answers,
                        final_fields=found.draft.final_fields,
                        revision=found.draft.revision,
                        saved_at=found.draft.saved_at or timezone.now(),
                    )
            bump_learner_for_user(request.user)
        for message in error.messages:
            messages.error(request, message, extra_tags="homework")
        return redirect(page)
    if isinstance(result, HttpResponse) and result.status_code not in (301, 302, 303):
        return result
    return redirect(page)


@dataclass(frozen=True)
class _DraftHomeworkMeta:
    placement: CohortSharedModule
    full_questions: list[Question]
    public_questions: list[PublicQuestion]


class _DraftHomeworkNotFound(Exception):
    pass


_DRAFT_HOMEWORK_CACHE: SharedTTLCache[tuple[int, tuple[str, ...]], _DraftHomeworkMeta] = (
    SharedTTLCache(
        "courses.homework_draft_meta",
        ttl_seconds=300.0,
        invalidated_by_labels=frozenset(
            {
                "courses.course",
                "courses.cohort",
                "courses.homework",
                "courses.question",
                "courses.cohortsharedmodule",
                "courses.sharedmodule",
                "courses.sharedcurriculum",
            }
        ),
    )
)


def _draft_homework_meta(homework_id: int) -> _DraftHomeworkMeta | None:
    from courses.services.module_homework import serialize_public_question

    cache_key = (homework_id, _savepoint_scope())

    def compute() -> _DraftHomeworkMeta:
        placement = (
            CohortSharedModule.objects.filter(terminal_homework_id=homework_id)
            .select_related(
                "cohort",
                "terminal_homework",
                "shared_module",
                "shared_module__curriculum__course",
            )
            .first()
        )
        if placement is None or placement.terminal_homework is None:
            raise _DraftHomeworkNotFound
        course = placement.shared_module.curriculum.course
        if placement.cohort.course_id == course.pk:
            placement.cohort.course = course
        if placement.terminal_homework.course_id == placement.cohort_id:
            placement.terminal_homework.course = placement.cohort
        full = list(Question.objects.filter(homework_id=homework_id).order_by("id"))
        public = [
            serialize_public_question(question, number)
            for number, question in enumerate(full, start=1)
        ]
        return _DraftHomeworkMeta(
            placement=placement,
            full_questions=full,
            public_questions=public,
        )

    try:
        return _DRAFT_HOMEWORK_CACHE.get_or_compute(cache_key, compute)
    except _DraftHomeworkNotFound:
        return None


@dataclass(frozen=True)
class _DraftAutosaveUserState:
    mode: str
    enrollment: EnrollmentSnapshot | None
    draft: HomeworkDraft | None
    submission: SubmissionSnapshot | None
    submission_answers: list[AnswerSnapshot] | None


def _decode_json_value(value: Any) -> Any:
    if isinstance(value, str):
        import json

        return json.loads(value)
    return value


def _load_draft_autosave_user_state(
    user: Any,
    placement: CohortSharedModule,
    homework: Homework,
    *,
    live_key: str,
    practice_key: str,
    need_submission: bool,
) -> _DraftAutosaveUserState:
    from django.db.models import Subquery
    from django.db.models.functions import JSONObject
    from django.utils.dateparse import parse_datetime

    from course_management.mail_payloads import normalized_user_email

    course = placement.shared_module.curriculum.course
    cohort = placement.cohort
    email = normalized_user_email(user)
    accepting = homework_accepting_submissions(homework)
    is_pg = _is_postgresql()

    annotations: dict[str, Any] = {
        "_enrollment": Subquery(
            Enrollment.objects.filter(student_id=user.pk, course_id=cohort.pk)
            .annotate(
                payload=JSONObject(
                    id="pk",
                    disable_learning_in_public="disable_learning_in_public",
                )
            )
            .values("payload")[:1]
        ),
        "_draft_live": Subquery(
            HomeworkDraft.objects.filter(user_id=user.pk, assignment_key=live_key)
            .annotate(
                payload=JSONObject(
                    id="pk",
                    token="token",
                    revision="revision",
                    answers="answers",
                    final_fields="final_fields",
                )
            )
            .values("payload")[:1]
        ),
        "_draft_practice": Subquery(
            HomeworkDraft.objects.filter(user_id=user.pk, assignment_key=practice_key)
            .annotate(
                payload=JSONObject(
                    id="pk",
                    token="token",
                    revision="revision",
                    answers="answers",
                    final_fields="final_fields",
                )
            )
            .values("payload")[:1]
        ),
    }
    if not accepting:
        annotations["_has_submission"] = Exists(
            Submission.objects.filter(homework_id=homework.pk, student_id=user.pk)
        )
    elif cohort.delivery_mode == DeliveryMode.LIVE:
        if not user.is_staff:
            annotations["_has_self_paced"] = Exists(
                Enrollment.objects.filter(
                    student_id=user.pk,
                    course__course_id=course.pk,
                    course__delivery_mode=DeliveryMode.SELF_PACED,
                )
            )
            reg_filter = (
                Q(user_id=user.pk) | Q(email_normalized=email) if email else Q(user_id=user.pk)
            )
            annotations["_has_cohort_reg"] = Exists(
                CourseRegistration.objects.filter(reg_filter, course_id=cohort.pk)
            )
            if cohort.requires_registration_approval and email:
                annotations["_wall_approved"] = Exists(
                    CourseRegistration.objects.filter(
                        course_id=cohort.pk,
                        email_normalized=email,
                        status=CourseRegistration.Status.APPROVED,
                    )
                )
        if need_submission:
            annotations["_submission"] = Subquery(
                Submission.objects.filter(homework_id=homework.pk, student_id=user.pk)
                .order_by("pk")
                .annotate(
                    payload=JSONObject(
                        id="pk",
                        homework_id="homework_id",
                        student_id="student_id",
                        submitted_at="submitted_at",
                        total_score="total_score",
                        questions_score="questions_score",
                        faq_score="faq_score",
                        learning_in_public_score="learning_in_public_score",
                        homework_link="homework_link",
                        time_spent_lectures="time_spent_lectures",
                        time_spent_homework="time_spent_homework",
                        problems_comments="problems_comments",
                        faq_contribution_url="faq_contribution_url",
                        learning_in_public_links="learning_in_public_links",
                    )
                )
                .values("payload")[:1]
            )
            if is_pg:
                annotations["_submission_answers"] = _PgJsonArraySubquery(
                    Answer.objects.filter(
                        submission_id=Subquery(
                            Submission.objects.filter(homework_id=homework.pk, student_id=user.pk)
                            .order_by("pk")
                            .values("pk")[:1]
                        )
                    )
                    .order_by("pk")
                    .annotate(
                        payload=JSONObject(
                            question_id="question_id",
                            answer_text="answer_text",
                            is_correct="is_correct",
                        )
                    )
                    .values("payload")
                )

    row = (
        User.objects.filter(pk=user.pk).annotate(**annotations).values(*annotations.keys()).first()
        or {}
    )

    enr_data = _decode_json_value(row.get("_enrollment"))
    enrollment: EnrollmentSnapshot | None = None
    if isinstance(enr_data, dict):
        enrollment = EnrollmentSnapshot(
            id=enr_data["id"],
            course_id=cohort.pk,
            family_id=course.pk,
            delivery_mode=cohort.delivery_mode,
            visible=cohort.visible,
            year=cohort.year,
            identifier=cohort.identifier,
            start_date=cohort.start_date,
            end_date=cohort.end_date,
            finished=cohort.finished,
            total_score=0,
            certificate_url=None,
            disable_learning_in_public=bool(enr_data.get("disable_learning_in_public")),
            course_slug=cohort.slug,
            family_slug=course.slug,
        )

    if not accepting:
        mode = SUBMITTED if row.get("_has_submission") else PRACTICE
    elif cohort.delivery_mode != DeliveryMode.LIVE:
        mode = PRACTICE
    elif (
        not user.is_staff
        and enrollment is None
        and row.get("_has_self_paced")
        and not row.get("_has_cohort_reg")
    ):
        mode = PRACTICE
    elif (
        cohort.requires_registration_approval
        and not user.is_staff
        and (not email or not row.get("_wall_approved"))
    ):
        mode = BLOCKED
    else:
        mode = LIVE

    is_live_embedded = mode == LIVE and embedded_homework_enabled(course)
    selected_key = live_key if is_live_embedded else practice_key
    raw_draft = _decode_json_value(
        row.get("_draft_live") if is_live_embedded else row.get("_draft_practice")
    )
    draft: HomeworkDraft | None = None
    if isinstance(raw_draft, dict):
        token_val = raw_draft.get("token")
        draft = HomeworkDraft(
            id=raw_draft["id"],
            user_id=user.pk,
            assignment_key=selected_key,
            token=uuid.UUID(token_val) if isinstance(token_val, str) else token_val,
            revision=raw_draft["revision"],
            answers=_decode_json_value(raw_draft.get("answers")) or {},
            final_fields=_decode_json_value(raw_draft.get("final_fields")) or {},
        )
        HomeworkDraft.user.field.set_cached_value(draft, user)

    submission: SubmissionSnapshot | None = None
    submission_answers: list[AnswerSnapshot] | None = None
    if need_submission and is_live_embedded:
        sub_data = _decode_json_value(row.get("_submission"))
        if isinstance(sub_data, dict):
            raw_sub_at = sub_data.get("submitted_at")
            submission = SubmissionSnapshot(
                id=sub_data["id"],
                homework_id=sub_data["homework_id"],
                student_id=sub_data["student_id"],
                submitted_at=(
                    parse_datetime(raw_sub_at) if isinstance(raw_sub_at, str) else raw_sub_at
                ),
                total_score=sub_data.get("total_score") or 0,
                questions_score=sub_data.get("questions_score") or 0,
                faq_score=sub_data.get("faq_score") or 0,
                learning_in_public_score=sub_data.get("learning_in_public_score") or 0,
                homework_link=sub_data.get("homework_link"),
                time_spent_lectures=sub_data.get("time_spent_lectures"),
                time_spent_homework=sub_data.get("time_spent_homework"),
                problems_comments=sub_data.get("problems_comments") or "",
                faq_contribution_url=sub_data.get("faq_contribution_url"),
                learning_in_public_links=_decode_json_value(
                    sub_data.get("learning_in_public_links")
                ),
            )
            if is_pg:
                raw_answers = _decode_json_value(row.get("_submission_answers")) or []
                submission_answers = [
                    AnswerSnapshot(
                        question_id=item["question_id"],
                        answer_text=item.get("answer_text"),
                        is_correct=bool(item.get("is_correct")),
                    )
                    for item in raw_answers
                ]
            else:
                submission_answers = [
                    AnswerSnapshot(
                        question_id=q_id,
                        answer_text=a_text,
                        is_correct=bool(is_corr),
                    )
                    for q_id, a_text, is_corr in Answer.objects.filter(submission_id=submission.id)
                    .order_by("pk")
                    .values_list("question_id", "answer_text", "is_correct")
                ]

    return _DraftAutosaveUserState(
        mode=mode,
        enrollment=enrollment,
        draft=draft,
        submission=submission,
        submission_answers=submission_answers,
    )


def _pg_atomic_update_draft_answer(
    user_id: int,
    key: str,
    *,
    question_key: str,
    answer: list[str] | str,
    revision: int,
    token: uuid.UUID,
) -> int | None:
    """Atomically patch one answer on PostgreSQL without a primary read-back."""

    import json

    from community_base.homework_steps.services import MAX_ANSWER_BYTES
    from django.db import connections

    primary = router.db_for_write(HomeworkDraft)
    conn = connections[primary]
    table = conn.ops.quote_name(HomeworkDraft._meta.db_table)
    saved_at = timezone.now()
    if answer in ("", []):
        new_answers_expr = "answers - %s"
        answer_params: list[Any] = [question_key]
    else:
        new_answers_expr = "answers || %s::jsonb"
        answer_params = [json.dumps({question_key: answer}, ensure_ascii=False)]

    sql = (
        f"UPDATE {table} "
        f"SET answers = {new_answers_expr}, revision = revision + 1, saved_at = %s "
        "WHERE user_id = %s AND assignment_key = %s AND token = %s AND revision = %s "
        f"AND octet_length(jsonb_build_object('answers', {new_answers_expr}, "
        "'final_fields', final_fields)::text) <= %s "
        "RETURNING revision"
    )
    params = [
        *answer_params,
        saved_at,
        user_id,
        key,
        str(token),
        revision,
        *answer_params,
        MAX_ANSWER_BYTES,
    ]
    with conn.cursor() as cursor:
        cursor.execute(sql, params)
        row = cursor.fetchone()
    return int(row[0]) if row is not None else None


def _autosave_draft(
    user: Any,
    assignment: Assignment,
    initial_answer: tuple[StepQuestion, str | list[str]],
    revision: int,
    token: uuid.UUID,
    *,
    live_seed: tuple[CohortSharedModule, Homework, list[Question], Any] | None,
    seed_submission: Any = None,
    seed_submission_loaded: bool = False,
    seed_answers: list[Any] | None = None,
) -> tuple[HomeworkDraft | None, bool]:
    draft = _existing_draft(user, assignment.key)
    if draft is None and revision == 0:
        if live_seed is not None:
            return _seed_live_draft(
                user,
                *live_seed,
                token,
                initial_answer=initial_answer,
                assume_missing=True,
                submission=seed_submission,
                submission_loaded=seed_submission_loaded,
                answers=seed_answers,
            )
        return draft_for_first_write(
            user, assignment, token, initial_answer=initial_answer, assume_missing=True
        )
    primary = router.db_for_write(HomeworkDraft)
    if router.db_for_read(HomeworkDraft) != primary and (
        draft is None or draft.token != token or draft.revision != revision
    ):
        # A stale standby read cannot prove that the posted version is gone.
        draft = (
            HomeworkDraft.objects.using(primary)
            .filter(user=user, assignment_key=assignment.key)
            .first()
        )
    return draft, False


@require_POST
def save_embedded_answer(request: HttpRequest, homework_id: int, question_key: str) -> JsonResponse:
    """Autosave exactly one answer at the caller's draft revision (AISL's endpoint)."""

    if not request.user.is_authenticated:
        return JsonResponse({"error": "Authentication required"}, status=401)
    meta = _draft_homework_meta(homework_id)
    if meta is None:
        return JsonResponse({"error": "Homework not found"}, status=404)
    placement = meta.placement
    course = placement.shared_module.curriculum.course
    module = placement.shared_module
    homework = placement.terminal_homework
    assert homework is not None

    from courses.views.homework_steps import assignment_key

    raw_revision = request.POST.get("revision", "")
    live_key = assignment_key(homework)
    practice_key = f"practice-module:{module.pk}"
    user = request.user
    user_state = _load_draft_autosave_user_state(
        user,
        placement,
        homework,
        live_key=live_key,
        practice_key=practice_key,
        need_submission=(raw_revision == "0"),
    )
    mode = user_state.mode
    enrollment = user_state.enrollment
    if mode == LIVE and embedded_homework_enabled(course):
        full = meta.full_questions
        assignment = _live_assignment(placement, homework, full, None, enrollment)
    elif mode == PRACTICE:
        full = []
        assignment = practice_assignment(module, meta.public_questions)
    else:
        return JsonResponse({"error": "This homework is not open for answers."}, status=403)
    question = next((item for item in assignment.questions if item.key == question_key), None)
    if question is None:
        return JsonResponse({"error": "Question does not belong to this homework"}, status=404)
    token = _posted_token(request)
    if token is None:
        return JsonResponse({"error": "Draft changed. Reload and try again."}, status=409)
    try:
        revision = int(raw_revision)
        if revision < 0:
            raise ValueError
    except ValueError:
        return JsonResponse({"error": "Invalid revision"}, status=400)
    answer: list[str] | str = (
        request.POST.getlist("answer")
        if question.type == "checkbox"
        else request.POST.get("answer", "")
    )

    from core.request_cache import current_memo

    memo = current_memo()
    if memo is not None:
        memo[("courses.module_homework.prefetched_draft", user.pk, assignment.key)] = (
            user_state.draft
        )

    if revision > 0 and _is_postgresql():
        try:
            validate_answer(question, answer)
        except ValidationError as error:
            return JsonResponse({"error": " ".join(error.messages)}, status=400)
        draft = _existing_draft(user, assignment.key)
        if draft is not None and draft.token == token and draft.revision == revision:
            try:
                draft = save_answer(
                    user,
                    assignment,
                    question_key=question.key,
                    answer=answer,
                    revision=revision,
                    token=token,
                    draft=draft,
                )
            except DraftConflict:
                return JsonResponse({"error": "Draft changed. Reload and try again."}, status=409)
            except ValidationError as error:
                return JsonResponse({"error": " ".join(error.messages)}, status=400)
            bump_learner_state(user_ids=[user.pk])
            return JsonResponse({"revision": draft.revision, "saved": True})
        updated_revision = _pg_atomic_update_draft_answer(
            user.pk,
            assignment.key,
            question_key=question.key,
            answer=answer,
            revision=revision,
            token=token,
        )
        if updated_revision is None:
            return JsonResponse({"error": "Draft changed. Reload and try again."}, status=409)
        bump_learner_state(user_ids=[user.pk])
        return JsonResponse({"revision": updated_revision, "saved": True})

    try:
        draft, saved_on_insert = _autosave_draft(
            user,
            assignment,
            (question, answer),
            revision,
            token,
            live_seed=(placement, homework, full, enrollment) if mode == LIVE else None,
            seed_submission=user_state.submission,
            seed_submission_loaded=(revision == 0 and mode == LIVE),
            seed_answers=user_state.submission_answers,
        )
    except ValidationError as error:
        return JsonResponse({"error": " ".join(error.messages)}, status=400)
    if saved_on_insert and draft is not None:
        return JsonResponse({"revision": draft.revision, "saved": True})
    if draft is None or draft.token != token:
        return JsonResponse({"error": "Draft changed. Reload and try again."}, status=409)
    try:
        if draft.revision != revision:
            validate_answer(question, answer)
            raise DraftConflict
        draft = save_answer(
            request.user,
            assignment,
            question_key=question.key,
            answer=answer,
            revision=revision,
            token=token,
            draft=draft,
        )
    except DraftConflict:
        return JsonResponse({"error": "Draft changed. Reload and try again."}, status=409)
    except ValidationError as error:
        return JsonResponse({"error": " ".join(error.messages)}, status=400)
    bump_learner_state(user_ids=[request.user.pk])
    return JsonResponse({"revision": draft.revision, "saved": True})


def _lesson_embedded_with_bundle(
    request: HttpRequest,
    course: Course,
    module: SharedModule,
    lesson: SharedLesson,
    homework: Homework | None = None,
    *,
    enrollments: ReaderEnrollments | None = None,
    questions: list[Question] | None = None,
) -> tuple[EmbeddedHomework, ModuleHomeworkPublicBundle | None] | None:
    """Resolve a lesson's anchored-question homework from the shared module bundle."""

    if homework is None:
        if enrollments is None:
            enrollments = reader_enrollments(request.user, course)
        placement = module_homework_placement(course, module, enrollments)
        homework = placement.terminal_homework if placement is not None else None
    if homework is None:
        return None
    hw_questions = questions if questions is not None else public_questions(homework)
    if not any(question.lesson_id == lesson.pk for question in hw_questions):
        return None
    hw_bundle: ModuleHomeworkPublicBundle | None = None
    try:
        hw_bundle = _module_homework_bundle(course.slug, module.slug, user=request.user)
    except Http404:
        found = embedded_homework(request, course, module, enrollments=enrollments)
    else:
        resolved = _embedded_homework_from_bundle(request, hw_bundle, enrollments=enrollments)
        found = resolved[0] if resolved is not None else None
    if found is None or _answered_on_cohort_page(course, found):
        return None
    return found, hw_bundle


def lesson_embedded(
    request: HttpRequest,
    course: Course,
    module: SharedModule,
    lesson: SharedLesson,
    homework: Homework | None = None,
    *,
    enrollments: ReaderEnrollments | None = None,
    questions: list[Question] | None = None,
) -> EmbeddedHomework | None:
    """The anchored-question homework of one lesson page, or ``None``."""

    resolved = _lesson_embedded_with_bundle(
        request,
        course,
        module,
        lesson,
        homework,
        enrollments=enrollments,
        questions=questions,
    )
    return resolved[0] if resolved is not None else None


def lesson_embedded_questions(
    request: HttpRequest,
    course: Course,
    module: SharedModule,
    lesson: SharedLesson,
    homework: Homework | None = None,
    *,
    enrollments: ReaderEnrollments | None = None,
) -> dict[str, object]:
    """The anchored-question block of one lesson page, or nothing."""

    resolved = _lesson_embedded_with_bundle(
        request, course, module, lesson, homework, enrollments=enrollments
    )
    if resolved is None:
        return {}
    found, hw_bundle = resolved
    rows = [row for row in found.rows if row.question.lesson_id == lesson.pk]
    if not rows:
        return {}
    return embedded_questions_context(found, rows, bundle=hw_bundle)


__all__ = (
    "PUBLIC",
    "course_rail",
    "embedded_homework",
    "embedded_questions_context",
    "has_prefetched_module_homework_bundle",
    "lesson_embedded",
    "lesson_embedded_questions",
    "lessons_of",
    "module_homework_bundle_cache_entry",
    "module_homework_view",
    "save_embedded_answer",
)
