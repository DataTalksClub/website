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
import copy
import json
import posixpath
import re
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import date
from functools import lru_cache
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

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
from django.utils.cache import add_never_cache_headers
from django.utils.crypto import salted_hmac
from django.utils.functional import lazy
from django.utils.html import escape
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from core.db_router import _wrote_in_request, request_has_written
from core.shared_public_cache import CONTENT_VALUE_TTL_SECONDS, shared_public_value
from core.ttl_cache import SharedTTLCache, TieredTTLCache
from course_management.observability import record_event
from courses.course_state import (
    cohort_last_deadlines,
    cohort_runs_today,
    homework_is_live,
    live_cohort_is_running,
)
from courses.models import (
    Cohort,
    CohortSharedModule,
    Course,
    CourseRegistration,
    DeliveryMode,
    Enrollment,
    SharedCurriculum,
    SharedLesson,
    SharedModule,
)
from courses.models.cohort import User
from courses.models.homework import Answer, Homework, HomeworkState, Question, Submission
from courses.models.project import Project, ProjectState, ProjectSubmission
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
    _FORM_COLUMNS,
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
    SubmissionInputs,
    _PgJsonArraySubquery,
    answer_mode,
    archive_placement,
    bump_user_stamp_fast,
    coalesce_orm_draft_stamp_bump,
    coalesce_post_shared_cache_writes,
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
    note_primary_autocommit_lsn,
    peek_tiered_cache,
    persist_module_submission,
    practice_assignment,
    public_questions,
    reader_enrollments,
    select_homework_placement,
    serialize_public_question,
    split_question_sections,
    store_tiered_cache_value,
    strip_submit_results_section,
    tiered_get_or_compute_deferred,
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

LIVE_DRAFT_UNAVAILABLE = (
    "This homework is no longer open for submissions from this form. "
    "Your latest changes were not saved."
)


class LiveDraftUnavailable(Exception):
    """A form opened for a graded submission can no longer save its live draft."""


@dataclass(frozen=True)
class PreparedQuestionMeta:
    question: PublicQuestion
    prompt_html: str
    prompt_label: str
    lead_html: str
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
    #: Closest-match guidance shown inline on numerical/float choice questions.
    closest_match_note: str = ""

    @property
    def options_in_prompt(self) -> bool:
        return bool(self.prompt_html) and all(
            escape(option.label) in self.prompt_html for option in self.question.options
        )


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


@lru_cache(maxsize=256)
def _render_question_fragment(source: str) -> str:
    # Only public, rewritten source is memoized. Never cache a learner's answers
    # or the controls generated from them. Keep the same sanitizer as the intro.
    from courses.registration import render_markdown

    return render_markdown(source)


# Django's string proxy survives shared-cache pickling without evaluating the
# hidden steps. A lesson can still request several anchored questions at once.
_question_fragment = lazy(_render_question_fragment, str)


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
        prompts[key] = _question_fragment(body.strip()) if body.strip() else ""
        if lead:
            leads[key] = _question_fragment(lead)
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
        # Capture the POST generation before fetching rows so an opening
        # committed during this render cannot tag old rows as current.
        shared_write_cache = _MODULE_HOMEWORK_WRITE_META_CACHE._shared
        write_generation = None
        with contextlib.suppress(Exception):
            write_generation = (
                shared_write_cache._backend().get(shared_write_cache._generation_key()) or ""
            )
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
        module: SharedModule | None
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

        placement_rows = (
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
        if _is_postgresql():
            from django.db.models.functions import JSONObject

            # Fetch the ordered questions alongside their owning homework. The
            # scored view needs full rows, including the private answer fields.
            question_fields = tuple(f.attname for f in Question._meta.concrete_fields)
            question_rows = (
                Question.objects.filter(homework_id=OuterRef("terminal_homework_id"))
                .order_by("id")
                .annotate(payload=JSONObject(**{name: name for name in question_fields}))
                .values("payload")
            )
            placement_rows = placement_rows.annotate(
                _questions_json=_PgJsonArraySubquery(question_rows)
            )
        placements = tuple(placement_rows)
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
        if _is_postgresql():
            for placement in placements:
                rows = _decode_json_value(placement.__dict__.pop("_questions_json"))
                assert placement.terminal_homework_id is not None
                questions_by_hw[placement.terminal_homework_id] = [
                    Question.from_db(
                        placement._state.db, question_fields, [row[k] for k in question_fields]
                    )
                    for row in rows
                ]
        elif distinct_homeworks:
            for q in Question.objects.filter(
                homework_id__in=list(distinct_homeworks.keys())
            ).order_by("id"):
                questions_by_hw[q.homework_id].append(q)

        homework_bundles: dict[int, ModuleHomeworkItemBundle] = {}
        full_by_hw_meta: dict[int, tuple[Question, ...]] = {}
        pub_by_hw_meta: dict[int, tuple[PublicQuestion, ...]] = {}
        prac_by_hw_meta: dict[int, Assignment] = {}
        for hw_id, hw in distinct_homeworks.items():
            full_qs = tuple(questions_by_hw[hw_id])
            pub_qs = tuple(
                serialize_public_question(q, idx) for idx, q in enumerate(full_qs, start=1)
            )
            prac_assign = practice_assignment(module, list(pub_qs))
            full_by_hw_meta[hw_id] = full_qs
            pub_by_hw_meta[hw_id] = pub_qs
            prac_by_hw_meta[hw_id] = prac_assign
            sections = _build_sections_from_rewritten(course, hw, pub_qs, public_urls)
            q_meta: list[PreparedQuestionMeta] = []
            for pub_q in pub_qs:
                p_html = sections.prompts.get(pub_q.key, "")
                p_label = sections.labels.get(pub_q.key, "")
                l_html = sections.leads.get(pub_q.key, "")
                c_note = CLOSEST_MATCH_NOTE if is_closest_match_question(pub_q) else ""
                q_meta.append(
                    PreparedQuestionMeta(
                        question=pub_q,
                        prompt_html=p_html,
                        prompt_label=p_label,
                        lead_html=l_html,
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
                practice_assignment=prac_assign,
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

        _seed_module_homework_write_meta(
            course_slug,
            module_slug,
            _ModuleHomeworkWriteMeta(
                course=course,
                module=module,
                placements=placements,
                full_questions_by_hw=full_by_hw_meta,
                public_questions_by_hw=pub_by_hw_meta,
                practice_assignments_by_hw=prac_by_hw_meta,
                family_runs_self_paced=family_runs_self_paced,
            ),
            generation=write_generation,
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


def _draft_form_version_matches(request: HttpRequest, draft: HomeworkDraft | None) -> bool:
    # Native homework forms send the same revision as autosave. For older
    # callers without that field, the write still compares its loaded revision.
    revision = request.POST.get("revision")
    return (draft is None or _posted_token(request) == draft.token) and (
        revision is None or revision == str(draft.revision if draft else 0)
    )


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
    if draft is None and _draft_form_version_matches(request, None):
        draft, _ = draft_for_first_write(request.user, assignment, token)
    return draft if draft is not None else _unsaved_draft(request.user, assignment)


def _select_bundle_placement(
    bundle: ModuleHomeworkPublicBundle,
    enrollments: ReaderEnrollments,
) -> CohortSharedModule | None:
    if not bundle.placements:
        return None
    live_ids = {
        cohort_id
        for cohort_id, enrollment in enrollments.by_cohort.items()
        if enrollment.course.delivery_mode == DeliveryMode.LIVE
    }
    return select_homework_placement(bundle.placements, live_ids)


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
    accepting = homework_accepting_submissions(homework)
    return answer_mode(
        cohort,
        accepting=accepting,
        submitted=submission is not None,
        self_paced_only=accepting
        and _reader_is_self_paced_only_from_bundle(user, cohort, bundle, enrollments),
        wall_blocked=wall_blocked,
    )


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

    assert user.pk is not None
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
    assert user.pk is not None
    from courses.services.learner_state import learner_value_active

    submission: Any = None
    if learner_value_active():
        from courses.services.learner_state import learner_submissions

        submission = learner_submissions(user).get(homework.pk)
    else:
        submission = Submission.objects.filter(homework=homework, student=user).first()
    from courses.services.self_paced import practice_notice

    accepting = homework_accepting_submissions(homework)
    mode = answer_mode(
        cohort,
        accepting=accepting,
        submitted=submission is not None,
        self_paced_only=(
            accepting
            and cohort.delivery_mode == DeliveryMode.LIVE
            and cohort.pk not in enrollments.by_cohort
            and bool(practice_notice(user, cohort))
        ),
        wall_blocked=registration_wall_blocks_user(cohort, user),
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
        with coalesce_post_shared_cache_writes():
            write_meta = _module_homework_write_meta(course_slug, segment)
            if write_meta is None:
                return None
            request.cache_view_override = "courses.views.module_homework.module_homework_view"  # type: ignore[attr-defined]
            return _handle_module_homework_post(request, write_meta)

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
    request: HttpRequest,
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
        "homework_recovery_scope": (
            salted_hmac(
                "module-homework-recovery", f"{request.user.pk}:{found.assignment.key}"
            ).hexdigest()
            if found.editable and found.assignment is not None
            else ""
        ),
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
                f"Last saved {stamp}. You can update your answers until the form closes."
            )
        else:
            submission_recorded_message = (
                "Your submitted answers are loaded below. "
                "You can update them until the form closes."
            )

    step_urls = (
        {meta.question.key: meta.step_url for meta in item.question_meta}
        if active_step.kind == "review"
        else None
    )
    running_practice = found.mode == PRACTICE and cohort_runs_today(found.cohort)
    review_rows = _review_rows(found, step_urls) if active_step.kind == "review" else []
    empty_review_rows = [row for row in review_rows if not row["answer"]]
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
            "review_rows": review_rows,
            "empty_review_rows": empty_review_rows,
            "empty_confirmation": _empty_confirmation(str(row["key"]) for row in empty_review_rows),
            "rail_homework_state": None,
            "rail_self_paced": self_paced,
            "show_practice_banner": found.mode == PRACTICE and not running_practice,
            "show_homework_closed": running_practice
            and not homework_accepting_submissions(homework),
            "homework_deadline_passed": homework.due_date <= timezone.now(),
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
            **embedded_questions_context(request, found, bundle=bundle),
        },
    )


@dataclass(frozen=True)
class _ModuleHomeworkWriteMeta:
    course: Course
    module: SharedModule
    placements: tuple[CohortSharedModule, ...]
    full_questions_by_hw: dict[int, tuple[Question, ...]]
    public_questions_by_hw: dict[int, tuple[PublicQuestion, ...]]
    practice_assignments_by_hw: dict[int, Assignment]
    family_runs_self_paced: bool


_MODULE_HOMEWORK_WRITE_META_CACHE: TieredTTLCache[
    tuple[str, str, tuple[str, ...]], _ModuleHomeworkWriteMeta | None
] = TieredTTLCache(
    "courses.module_homework_write_meta",
    ttl_seconds=5.0,
    shared_ttl_seconds=_HOMEWORK_PAGE_TTL_SECONDS,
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


def _seed_module_homework_write_meta(
    course_slug: str,
    module_slug: str,
    value: _ModuleHomeworkWriteMeta,
    *,
    generation: str | None,
) -> None:
    """Warm the lightweight POST write-meta cache when GET builds the module bundle."""

    from time import time as _wall_clock

    if generation is None:
        return
    cache_key = (course_slug, module_slug, _savepoint_scope())
    with contextlib.suppress(Exception):
        shared = _MODULE_HOMEWORK_WRITE_META_CACHE._shared
        shared._backend().set(
            shared._entry_key(cache_key),
            (generation, repr(cache_key), (_wall_clock(), value)),
            shared.ttl_seconds,
        )


def _module_homework_write_meta(
    course_slug: str, module_slug: str
) -> _ModuleHomeworkWriteMeta | None:
    from django.db.models import Subquery
    from django.db.models.functions import JSONObject
    from django.utils.dateparse import parse_date, parse_datetime

    cache_key = (course_slug, module_slug, _savepoint_scope())

    def compute() -> _ModuleHomeworkWriteMeta | None:
        self_paced_qs = Cohort.objects.filter(
            course_id=OuterRef("curriculum__course_id"),
            delivery_mode=DeliveryMode.SELF_PACED,
        )
        module: SharedModule | None
        if _is_postgresql():
            placements_sub = (
                CohortSharedModule.objects.filter(
                    shared_module_id=OuterRef("pk"),
                    cohort__visible=True,
                    terminal_homework__isnull=False,
                )
                .order_by("-cohort__year", "-cohort__identifier", "position", "id")
                .annotate(
                    payload=JSONObject(
                        id="pk",
                        cohort_id="cohort_id",
                        shared_module_id="shared_module_id",
                        position="position",
                        terminal_homework_id="terminal_homework_id",
                        co_slug="cohort__slug",
                        co_title="cohort__title",
                        co_identifier="cohort__identifier",
                        co_year="cohort__year",
                        co_delivery_mode="cohort__delivery_mode",
                        co_curriculum_format="cohort__curriculum_format",
                        co_visible="cohort__visible",
                        co_finished="cohort__finished",
                        co_start_date="cohort__start_date",
                        co_end_date="cohort__end_date",
                        co_requires_approval="cohort__requires_registration_approval",
                        co_problems_comments="cohort__homework_problems_comments_field",
                        hw_slug="terminal_homework__slug",
                        hw_title="terminal_homework__title",
                        hw_state="terminal_homework__state",
                        hw_due_date="terminal_homework__due_date",
                        hw_starts_at="terminal_homework__starts_at",
                        hw_lip_cap="terminal_homework__learning_in_public_cap",
                        hw_url_field="terminal_homework__homework_url_field",
                        hw_lectures_field="terminal_homework__time_spent_lectures_field",
                        hw_homework_field="terminal_homework__time_spent_homework_field",
                        hw_faq_field="terminal_homework__faq_contribution_field",
                    )
                )
                .values("payload")
            )
            hw_ids_sub = CohortSharedModule.objects.filter(
                shared_module_id=OuterRef(OuterRef("pk")),
                cohort__visible=True,
                terminal_homework__isnull=False,
            ).values("terminal_homework_id")
            questions_sub = (
                Question.objects.filter(homework_id__in=Subquery(hw_ids_sub))
                .order_by("id")
                .annotate(
                    payload=JSONObject(
                        id="pk",
                        homework_id="homework_id",
                        text="text",
                        question_type="question_type",
                        answer_type="answer_type",
                        possible_answers="possible_answers",
                        source_question_id="source_question_id",
                        source_option_ids="source_option_ids",
                        scores_for_correct_answer="scores_for_correct_answer",
                        lesson_id="lesson_id",
                    )
                )
                .values("payload")
            )
            module = (
                SharedModule.objects.filter(
                    curriculum__course__slug=course_slug,
                    curriculum__course__visible=True,
                    slug=module_slug,
                    published=True,
                )
                .select_related("curriculum__course")
                .defer(*RAIL_MODULE_DEFERRED_FIELDS)
                .annotate(
                    _family_runs_self_paced=Exists(self_paced_qs),
                    _placements_json=_PgJsonArraySubquery(placements_sub),
                    _questions_json=_PgJsonArraySubquery(questions_sub),
                )
                .first()
            )
            if module is None:
                return None
            course = module.curriculum.course
            family_runs_self_paced = bool(getattr(module, "_family_runs_self_paced", False))
            raw_placements = _decode_json_value(getattr(module, "_placements_json", None)) or []
            raw_questions = _decode_json_value(getattr(module, "_questions_json", None)) or []
            built_placements: list[CohortSharedModule] = []
            hw_by_id: dict[int, Homework] = {}
            for p_raw in raw_placements:
                s_date = p_raw.get("co_start_date")
                e_date = p_raw.get("co_end_date")
                due_val = p_raw.get("hw_due_date")
                cohort = Cohort(
                    id=int(p_raw["cohort_id"]),
                    course_id=course.pk,
                    slug=p_raw["co_slug"],
                    title=p_raw["co_title"],
                    identifier=p_raw["co_identifier"],
                    year=int(p_raw["co_year"]),
                    delivery_mode=p_raw["co_delivery_mode"],
                    curriculum_format=p_raw["co_curriculum_format"],
                    visible=bool(p_raw["co_visible"]),
                    finished=bool(p_raw["co_finished"]),
                    start_date=parse_date(s_date) if isinstance(s_date, str) else s_date,
                    end_date=parse_date(e_date) if isinstance(e_date, str) else e_date,
                    requires_registration_approval=bool(p_raw["co_requires_approval"]),
                    homework_problems_comments_field=bool(p_raw["co_problems_comments"]),
                )
                cohort._state.adding = False
                cohort._state.db = "default"
                Cohort.course.field.set_cached_value(cohort, course)

                hw_id = int(p_raw["terminal_homework_id"])
                parsed_due = (
                    (parse_datetime(due_val) or timezone.now())
                    if isinstance(due_val, str)
                    else (due_val or timezone.now())
                )
                hw = Homework(
                    id=hw_id,
                    course_id=cohort.pk,
                    slug=p_raw["hw_slug"],
                    title=p_raw["hw_title"],
                    state=p_raw["hw_state"],
                    due_date=parsed_due,
                    starts_at=parse_datetime(p_raw["hw_starts_at"])
                    if p_raw.get("hw_starts_at")
                    else None,
                    learning_in_public_cap=int(p_raw["hw_lip_cap"]),
                    homework_url_field=bool(p_raw["hw_url_field"]),
                    time_spent_lectures_field=bool(p_raw["hw_lectures_field"]),
                    time_spent_homework_field=bool(p_raw["hw_homework_field"]),
                    faq_contribution_field=bool(p_raw["hw_faq_field"]),
                )
                hw._state.adding = False
                hw._state.db = "default"
                Homework.course.field.set_cached_value(hw, cohort)
                hw_by_id.setdefault(hw_id, hw)

                placement = CohortSharedModule(
                    id=int(p_raw["id"]),
                    cohort_id=cohort.pk,
                    shared_module_id=module.pk,
                    position=int(p_raw["position"]),
                    terminal_homework_id=hw_id,
                )
                placement._state.adding = False
                placement._state.db = "default"
                CohortSharedModule.cohort.field.set_cached_value(placement, cohort)
                CohortSharedModule.shared_module.field.set_cached_value(placement, module)
                CohortSharedModule.terminal_homework.field.set_cached_value(placement, hw)
                built_placements.append(placement)

            placements = tuple(built_placements)
            full_by_hw: dict[int, list[Question]] = {hid: [] for hid in hw_by_id}
            for q_raw in raw_questions:
                q_hw_id = int(q_raw["homework_id"])
                if q_hw_id not in full_by_hw:
                    continue
                q = Question(
                    id=int(q_raw["id"]),
                    homework_id=q_hw_id,
                    text=q_raw.get("text") or "",
                    question_type=q_raw["question_type"],
                    answer_type=q_raw.get("answer_type"),
                    possible_answers=q_raw.get("possible_answers"),
                    source_question_id=q_raw.get("source_question_id"),
                    source_option_ids=_decode_json_value(q_raw.get("source_option_ids")),
                    scores_for_correct_answer=int(q_raw.get("scores_for_correct_answer") or 0),
                    lesson_id=q_raw.get("lesson_id"),
                )
                q._state.adding = False
                q._state.db = "default"
                Question.homework.field.set_cached_value(q, hw_by_id[q_hw_id])
                full_by_hw[q_hw_id].append(q)
        else:
            module = (
                SharedModule.objects.filter(
                    curriculum__course__slug=course_slug,
                    curriculum__course__visible=True,
                    slug=module_slug,
                    published=True,
                )
                .select_related("curriculum__course")
                .defer(*RAIL_MODULE_DEFERRED_FIELDS)
                .annotate(_family_runs_self_paced=Exists(self_paced_qs))
                .first()
            )
            if module is None:
                return None
            course = module.curriculum.course
            family_runs_self_paced = bool(getattr(module, "_family_runs_self_paced", False))
            placements = tuple(
                CohortSharedModule.objects.filter(
                    shared_module_id=module.pk,
                    cohort__visible=True,
                    terminal_homework__isnull=False,
                )
                .select_related("cohort", "terminal_homework")
                .order_by("-cohort__year", "-cohort__identifier")
            )
            hw_ids: list[int] = []
            for placement in placements:
                placement.shared_module = module
                if placement.cohort.course_id == course.pk:
                    placement.cohort.course = course
                term_hw = placement.terminal_homework
                if term_hw is not None:
                    if term_hw.course_id == placement.cohort_id:
                        term_hw.course = placement.cohort
                    if term_hw.pk not in hw_ids:
                        hw_ids.append(term_hw.pk)
            full_by_hw = {hid: [] for hid in hw_ids}
            if hw_ids:
                for q in Question.objects.filter(homework_id__in=hw_ids).order_by("id"):
                    full_by_hw[q.homework_id].append(q)

        full_tuples = {hid: tuple(rows) for hid, rows in full_by_hw.items()}
        pub_tuples = {
            hid: tuple(serialize_public_question(q, idx) for idx, q in enumerate(rows, start=1))
            for hid, rows in full_tuples.items()
        }
        practice_by_hw = {
            hid: practice_assignment(module, list(pub_qs)) for hid, pub_qs in pub_tuples.items()
        }
        return _ModuleHomeworkWriteMeta(
            course=course,
            module=module,
            placements=placements,
            full_questions_by_hw=full_tuples,
            public_questions_by_hw=pub_tuples,
            practice_assignments_by_hw=practice_by_hw,
            family_runs_self_paced=family_runs_self_paced,
        )

    return tiered_get_or_compute_deferred(
        _MODULE_HOMEWORK_WRITE_META_CACHE, cache_key, compute, require_current_generation=True
    )


def _pg_upsert_module_draft(
    user_id: int,
    assignment_key_str: str,
    *,
    token: uuid.UUID,
    original_revision: int,
    new_revision: int,
    answers: dict[str, Any],
    final_fields: dict[str, Any],
    saved_at: Any,
    had_existing_row: bool,
    live_homework: Homework | None = None,
) -> int:
    """Persist a module homework draft in 1 primary query (INSERT ... ON CONFLICT / UPDATE)."""

    from django.db import connections

    primary = router.db_for_write(HomeworkDraft)
    conn = connections[primary]
    table = conn.ops.quote_name(HomeworkDraft._meta.db_table)
    answers_json = json.dumps(answers, ensure_ascii=False)
    fields_json = json.dumps(final_fields, ensure_ascii=False)
    prior_wrote = request_has_written()
    guard, guard_params = (
        _pg_live_homework_guard(conn.ops.quote_name, live_homework)
        if live_homework is not None
        else ("TRUE", [])
    )

    if had_existing_row:
        sql = (
            f"UPDATE {table} "
            "SET answers = %s::jsonb, final_fields = %s::jsonb, revision = %s, saved_at = %s "
            "WHERE user_id = %s AND assignment_key = %s AND token = %s::uuid AND revision = %s "
            f"AND {guard} "
            "RETURNING revision, pg_current_wal_insert_lsn()::text"
        )
        params: list[Any] = [
            answers_json,
            fields_json,
            new_revision,
            saved_at,
            user_id,
            assignment_key_str,
            str(token),
            original_revision,
            *guard_params,
        ]
    else:
        sql = (
            f"INSERT INTO {table} "
            '("user_id", "assignment_key", "answers", "final_fields", '
            '"token", "revision", "saved_at") '
            "SELECT %s, %s, %s::jsonb, %s::jsonb, %s::uuid, %s, %s "
            f"WHERE {guard} "
            'ON CONFLICT ("user_id", "assignment_key") DO UPDATE SET '
            '"answers" = EXCLUDED."answers", '
            '"final_fields" = EXCLUDED."final_fields", '
            '"revision" = EXCLUDED."revision", '
            '"saved_at" = EXCLUDED."saved_at" '
            f'WHERE {table}."token" = EXCLUDED."token" AND {table}."revision" = %s '
            "RETURNING revision, pg_current_wal_insert_lsn()::text"
        )
        params = [
            user_id,
            assignment_key_str,
            answers_json,
            fields_json,
            str(token),
            new_revision,
            saved_at,
            *guard_params,
            original_revision,
        ]

    with conn.cursor() as cursor:
        cursor.execute(sql, params)
        row = cursor.fetchone()
    if row is None:
        if not prior_wrote:
            _wrote_in_request.set(False)
        if live_homework is not None and not _live_homework_still_open(live_homework.pk):
            raise LiveDraftUnavailable
        raise DraftConflict
    note_primary_autocommit_lsn(conn, row[1])
    return int(row[0])


@dataclass(frozen=True)
class _PgModulePostUserState:
    placement: CohortSharedModule
    homework: Homework
    mode: str
    enrollment: Enrollment
    new_enrollment: bool
    existing_submission: Submission | None
    existing_submission_answers: list[Answer]
    draft: HomeworkDraft | None
    wall_clear: bool
    used_links: set[str]


def _load_module_post_user_state(
    user: Any,
    meta: _ModuleHomeworkWriteMeta,
    *,
    include_used_links: bool,
    include_submission_answers: bool,
    using: str | None = None,
) -> _PgModulePostUserState:
    """Load all per-learner rows for module homework POST in one PostgreSQL query."""

    from django.db.models import Value
    from django.db.models.functions import JSONObject
    from django.utils.dateparse import parse_datetime

    from course_management.mail_payloads import normalized_user_email
    from courses.views.homework_steps import assignment_key

    course = meta.course
    module = meta.module
    placements = meta.placements
    if using == "default":
        refreshed: list[CohortSharedModule] = []
        for p in placements:
            p_copy = copy.copy(p)
            assert p_copy.terminal_homework is not None
            fresh_hw = (
                Homework.objects.using("default")
                .select_related("course__course")
                .filter(pk=p_copy.terminal_homework.pk)
                .first()
            )
            if fresh_hw is not None:
                p_copy.cohort = fresh_hw.course
                p_copy.terminal_homework = fresh_hw
                refreshed.append(p_copy)
        placements = tuple(refreshed)

    cohort_ids = list({p.cohort_id for p in placements})
    hw_ids = list({p.terminal_homework.pk for p in placements if p.terminal_homework is not None})
    practice_key = f"dtc:practice:module:{module.pk}"
    candidate_keys = [
        practice_key,
        *(assignment_key(p.terminal_homework) for p in placements if p.terminal_homework),
    ]
    email = normalized_user_email(user)

    qs_user = User.objects.using(using) if using else User.objects
    qs_enr = Enrollment.objects.using(using) if using else Enrollment.objects
    qs_reg = CourseRegistration.objects.using(using) if using else CourseRegistration.objects
    qs_sub = Submission.objects.using(using) if using else Submission.objects
    qs_ans = Answer.objects.using(using) if using else Answer.objects
    qs_draft = HomeworkDraft.objects.using(using) if using else HomeworkDraft.objects
    qs_proj = ProjectSubmission.objects.using(using) if using else ProjectSubmission.objects

    annotations: dict[str, Any] = {
        "_enrollments": _PgJsonArraySubquery(
            qs_enr.filter(student_id=user.pk, course__course_id=course.pk)
            .order_by("pk")
            .annotate(
                payload=JSONObject(
                    id="pk",
                    course_id="course_id",
                    delivery_mode="course__delivery_mode",
                    disable_learning_in_public="disable_learning_in_public",
                )
            )
            .values("payload")
        ),
        "_submissions": _PgJsonArraySubquery(
            qs_sub.filter(student_id=user.pk, homework_id__in=hw_ids)
            .order_by("pk")
            .annotate(
                payload=JSONObject(
                    id="pk",
                    homework_id="homework_id",
                    enrollment_id="enrollment_id",
                    submitted_at="submitted_at",
                    **{name: name for name in _FORM_COLUMNS if name != "submitted_at"},
                )
            )
            .values("payload")
        ),
        "_drafts": _PgJsonArraySubquery(
            qs_draft.filter(user_id=user.pk, assignment_key__in=candidate_keys)
            .annotate(
                payload=JSONObject(
                    id="pk",
                    assignment_key="assignment_key",
                    token="token",
                    revision="revision",
                    answers="answers",
                    final_fields="final_fields",
                )
            )
            .values("payload")
        ),
    }

    needs_regs = not user.is_staff and (
        meta.family_runs_self_paced
        or any(p.cohort.requires_registration_approval for p in placements)
    )
    if needs_regs:
        reg_filter = Q(user_id=user.pk) | Q(email_normalized=email) if email else Q(user_id=user.pk)
        annotations["_registrations"] = _PgJsonArraySubquery(
            qs_reg.filter(reg_filter, course_id__in=cohort_ids)
            .annotate(
                payload=JSONObject(
                    course_id="course_id",
                    status="status",
                    email_normalized="email_normalized",
                )
            )
            .values("payload")
        )

    if include_submission_answers:
        annotations["_submission_answers"] = _PgJsonArraySubquery(
            qs_ans.filter(
                submission__student_id=user.pk,
                submission__homework_id__in=hw_ids,
            )
            .order_by("pk")
            .annotate(
                payload=JSONObject(
                    submission_id="submission_id",
                    question_id="question_id",
                    answer_text="answer_text",
                )
            )
            .values("payload")
        )

    lip_cohort_ids = list(
        {
            p.cohort_id
            for p in placements
            if p.terminal_homework is not None and p.terminal_homework.learning_in_public_cap > 0
        }
    )
    if include_used_links and lip_cohort_ids:
        hw_links = (
            qs_sub.filter(
                student_id=user.pk,
                homework__course_id__in=lip_cohort_ids,
                learning_in_public_links__isnull=False,
            )
            .order_by()
            .annotate(
                payload=JSONObject(
                    course_id="homework__course_id",
                    sub_id="pk",
                    links="learning_in_public_links",
                )
            )
            .values("payload")
        )
        proj_links = (
            qs_proj.filter(
                student_id=user.pk,
                project__course_id__in=lip_cohort_ids,
                volunteer_review_only=False,
                learning_in_public_links__isnull=False,
            )
            .order_by()
            .annotate(
                payload=JSONObject(
                    course_id="project__course_id",
                    sub_id=Value(0),
                    links="learning_in_public_links",
                )
            )
            .values("payload")
        )
        annotations["_used_links"] = _PgJsonArraySubquery(hw_links.union(proj_links, all=True))

    row = (
        qs_user.filter(pk=user.pk).annotate(**annotations).values(*annotations.keys()).first() or {}
    )
    enr_rows = _decode_json_value(row.get("_enrollments")) or []
    reg_rows = _decode_json_value(row.get("_registrations")) or []
    sub_rows = _decode_json_value(row.get("_submissions")) or []
    ans_rows = _decode_json_value(row.get("_submission_answers")) or []
    draft_rows = _decode_json_value(row.get("_drafts")) or []
    used_link_rows = _decode_json_value(row.get("_used_links")) or []

    live_enrolled_cohorts = {
        int(e["course_id"]) for e in enr_rows if e.get("delivery_mode") == DeliveryMode.LIVE
    }
    has_self_paced_enr = any(e.get("delivery_mode") == DeliveryMode.SELF_PACED for e in enr_rows)

    chosen_copy = copy.copy(select_homework_placement(placements, live_enrolled_cohorts))
    homework = chosen_copy.terminal_homework
    assert homework is not None
    cohort = chosen_copy.cohort

    enr_dict = next((e for e in enr_rows if int(e["course_id"]) == cohort.pk), None)
    sub_dict = next((s for s in sub_rows if int(s["homework_id"]) == homework.pk), None)

    has_cohort_reg = any(int(r["course_id"]) == cohort.pk for r in reg_rows)
    wall_approved = bool(
        email
        and any(
            int(r["course_id"]) == cohort.pk
            and r.get("email_normalized") == email
            and r.get("status") == CourseRegistration.Status.APPROVED
            for r in reg_rows
        )
    )
    needs_approval = cohort.requires_registration_approval and not user.is_staff
    wall_clear = not needs_approval or wall_approved

    accepting = homework_accepting_submissions(homework)
    mode = answer_mode(
        cohort,
        accepting=accepting,
        submitted=sub_dict is not None,
        self_paced_only=(
            not user.is_staff and enr_dict is None and has_self_paced_enr and not has_cohort_reg
        ),
        wall_blocked=not wall_clear,
    )

    enrollment = Enrollment(
        id=int(enr_dict["id"]) if enr_dict is not None else None,
        student=user,
        course=cohort,
        disable_learning_in_public=bool(
            enr_dict.get("disable_learning_in_public") if enr_dict is not None else False
        ),
    )

    existing_submission: Submission | None = None
    existing_answers: list[Answer] = []
    if sub_dict is not None:
        raw_sub_at = sub_dict.get("submitted_at")
        existing_submission = Submission(
            id=int(sub_dict["id"]),
            student=user,
            homework=homework,
            enrollment_id=int(sub_dict["enrollment_id"]),
            submitted_at=(
                (parse_datetime(raw_sub_at) if isinstance(raw_sub_at, str) else raw_sub_at)
                or timezone.now()
            ),
            homework_link=sub_dict.get("homework_link"),
            learning_in_public_links=_decode_json_value(sub_dict.get("learning_in_public_links")),
            time_spent_lectures=sub_dict.get("time_spent_lectures"),
            time_spent_homework=sub_dict.get("time_spent_homework"),
            problems_comments=sub_dict.get("problems_comments") or "",
            faq_contribution_url=sub_dict.get("faq_contribution_url"),
        )
        if include_submission_answers:
            existing_answers = [
                Answer(
                    submission_id=existing_submission.id,
                    question_id=int(a["question_id"]),
                    answer_text=a.get("answer_text"),
                )
                for a in ans_rows
                if int(a["submission_id"]) == existing_submission.id
            ]

    is_live_embedded = mode == LIVE and embedded_homework_enabled(course)
    target_key = assignment_key(homework) if is_live_embedded else practice_key
    draft_dict = next((d for d in draft_rows if d.get("assignment_key") == target_key), None)
    draft: HomeworkDraft | None = None
    if isinstance(draft_dict, dict):
        tok_val = draft_dict.get("token")
        draft = HomeworkDraft(
            id=int(draft_dict["id"]),
            user_id=user.pk,
            assignment_key=target_key,
            token=uuid.UUID(tok_val) if isinstance(tok_val, str) else tok_val,
            revision=int(draft_dict["revision"]),
            answers=_decode_json_value(draft_dict.get("answers")) or {},
            final_fields=_decode_json_value(draft_dict.get("final_fields")) or {},
        )
        HomeworkDraft.user.field.set_cached_value(draft, user)

    existing_sub_id = existing_submission.id if existing_submission is not None else 0
    used_links: set[str] = set()
    for item in used_link_rows:
        if (
            int(item.get("course_id") or 0) == cohort.pk
            and int(item.get("sub_id") or 0) != existing_sub_id
        ):
            for link in _decode_json_value(item.get("links")) or ():
                if link:
                    used_links.add(link)

    return _PgModulePostUserState(
        placement=chosen_copy,
        homework=homework,
        mode=mode,
        enrollment=enrollment,
        new_enrollment=(existing_submission is None and enr_dict is None),
        existing_submission=existing_submission,
        existing_submission_answers=existing_answers,
        draft=draft,
        wall_clear=wall_clear,
        used_links=used_links,
    )


def _handle_module_homework_post_postgresql(
    request: HttpRequest,
    meta: _ModuleHomeworkWriteMeta,
) -> HttpResponse:
    assert request.user.is_authenticated
    course = meta.course
    module = meta.module
    page = module_homework_path(course, module)
    failure_page = request.path
    request.private_response_required = True  # type: ignore[attr-defined]
    intent = _post_intent(request)
    next_step = request.POST.get("next_step", "").strip()
    has_any_lip_cap = any(
        p.terminal_homework is not None and p.terminal_homework.learning_in_public_cap > 0
        for p in meta.placements
    )
    include_used_links = (
        intent == "submit"
        and has_any_lip_cap
        and (
            LEARNING_IN_PUBLIC_KEY not in request.POST
            or bool(request.POST.get(LEARNING_IN_PUBLIC_KEY, "").strip())
        )
    )

    for attempt in range(2):
        state = _load_module_post_user_state(
            request.user,
            meta,
            include_used_links=include_used_links,
            include_submission_answers=True,
            using="default" if attempt > 0 else None,
        )
        homework = state.homework
        cohort = state.placement.cohort
        if _live_form_unavailable(request, homework, state.mode, course):
            return _refuse_live_form(request)
        if not embedded_homework_enabled(course) and state.mode in {LIVE, BLOCKED}:
            return redirect("cohort_homework", course.slug, cohort.identifier, homework.slug)
        if state.mode == BLOCKED:
            raise PermissionDenied("Registration approval is required before submitting.")
        if state.mode not in EDITABLE_MODES:
            messages.error(
                request, "This homework is not open for submissions.", extra_tags="homework"
            )
            return redirect(failure_page)
        if intent == "submit" and state.mode != LIVE:
            messages.error(
                request, "Practice answers are saved, never submitted.", extra_tags="homework"
            )
            return redirect(failure_page)

        token = _posted_token(request)
        if token is None:
            return _changed_elsewhere(request, failure_page)
        if not _draft_form_version_matches(request, state.draft):
            if attempt == 0:
                # The form may already have the revision from its last primary write.
                continue
            return _changed_elsewhere(request, failure_page)

        questions = list(meta.full_questions_by_hw.get(homework.pk, ()))
        if state.mode == PRACTICE:
            assignment = meta.practice_assignments_by_hw[homework.pk]
        else:
            assignment = _live_assignment(
                state.placement,
                homework,
                questions,
                state.existing_submission,
                state.enrollment if not state.new_enrollment else None,
                answers=state.existing_submission_answers,
            )

        had_existing_draft = state.draft is not None
        if state.draft is not None:
            draft = state.draft
        else:
            draft = _unsaved_draft(request.user, assignment)
            draft.token = token

        original_revision = draft.revision

        if intent != "submit":
            try:
                _save_posted(request, assignment, draft, bump_learner=False, persist=False)
                if draft.revision != original_revision or not had_existing_draft:
                    saved_at = draft.saved_at or timezone.now()
                    _pg_upsert_module_draft(
                        request.user.pk,
                        assignment.key,
                        token=token,
                        original_revision=original_revision,
                        new_revision=draft.revision,
                        answers=draft.answers,
                        final_fields=draft.final_fields,
                        saved_at=saved_at,
                        had_existing_row=had_existing_draft,
                        live_homework=homework if state.mode == LIVE else None,
                    )
                    bump_user_stamp_fast(request.user.pk)
            except LiveDraftUnavailable:
                return _refuse_live_form(request)
            except DraftConflict:
                if attempt == 0 and had_existing_draft:
                    continue
                return _changed_elsewhere(request, failure_page)
            except ValidationError as error:
                if draft.revision != original_revision:
                    try:
                        _pg_upsert_module_draft(
                            request.user.pk,
                            assignment.key,
                            token=token,
                            original_revision=original_revision,
                            new_revision=draft.revision,
                            answers=draft.answers,
                            final_fields=draft.final_fields,
                            saved_at=draft.saved_at or timezone.now(),
                            had_existing_row=had_existing_draft,
                            live_homework=homework if state.mode == LIVE else None,
                        )
                    except LiveDraftUnavailable:
                        return _refuse_live_form(request)
                    except DraftConflict:
                        pass
                    else:
                        bump_user_stamp_fast(request.user.pk)
                for message in error.messages:
                    messages.error(request, message, extra_tags="homework")
                return redirect(failure_page)

            step_qs = assignment.questions
            if _assignment_has_public_links(assignment):
                step_qs = step_qs[:-1]
            valid_keys = {"intro", "review"} | {item.key for item in step_qs}
            if next_step and next_step in valid_keys:
                return redirect(module_homework_step_path(course, module, next_step))
            _draft_saved_message(request, state.mode)
            return redirect(_return_path(request, page))

        # intent == "submit" and state.mode == LIVE
        draft_version = (draft.pk, original_revision, draft.token) if draft.pk is not None else None
        submission = (
            copy.copy(state.existing_submission)
            if state.existing_submission is not None
            else Submission(
                student=request.user,
                homework=homework,
                enrollment=state.enrollment,
            )
        )
        submission.submitted_at = timezone.now()
        inputs = SubmissionInputs(
            submission=submission,
            is_update=state.existing_submission is not None,
            enrollment=state.enrollment,
            new_enrollment=state.new_enrollment,
            draft=state.draft,
            wall_clear=state.wall_clear,
            used_links=state.used_links,
            prior_answers=state.existing_submission_answers,
        )
        try:
            if cohort.delivery_mode != DeliveryMode.LIVE or not homework_accepting_submissions(
                homework
            ):
                raise ValidationError("This homework is not open for submissions.")
            if not inputs.wall_clear:
                raise ValidationError("Registration approval is required.")
            _save_posted(request, assignment, draft, bump_learner=False, persist=False)
            _validate_submission_draft(assignment, draft)
            _require_empty_confirmation(request, assignment, draft)
            links: list[str] | None = None
            if _assignment_has_public_links(assignment):
                links = learning_in_public_links_from_answer(
                    draft.answers.get(LEARNING_IN_PUBLIC_KEY, "")
                )
            elif homework.learning_in_public_cap > 0:
                links = submission.learning_in_public_links or []
            if links and not include_used_links and attempt == 0:
                include_used_links = True
                continue
            apply_module_submission_fields(
                homework, submission, draft.final_fields, links, inputs.used_links
            )
            if not homework_accepting_submissions(homework):
                raise ValidationError("This homework is not open for submissions.")
            was_update = persist_module_submission(
                inputs,
                _module_submission_answers(submission, questions, draft),
                draft_version,
                build_homework_update_url(request, cohort, homework)
                if getattr(request.user, "email", "")
                else "",
                unseeded_draft_key=assignment.key if draft_version is None else None,
            )
        except EnrollmentRace:
            if not _live_homework_still_open(homework.pk):
                return _refuse_live_form(request)
            include_used_links = include_used_links or has_any_lip_cap
            continue
        except DraftConflict:
            if attempt == 0 and draft_version is None:
                # Standby may not yet have replayed the user's own recent draft save.
                continue
            bump_user_stamp_fast(request.user.pk)
            return _changed_elsewhere(request, failure_page)
        except ValidationError as error:
            if draft.revision != original_revision:
                try:
                    _pg_upsert_module_draft(
                        request.user.pk,
                        assignment.key,
                        token=token,
                        original_revision=original_revision,
                        new_revision=draft.revision,
                        answers=draft.answers,
                        final_fields=draft.final_fields,
                        saved_at=draft.saved_at or timezone.now(),
                        had_existing_row=had_existing_draft,
                        live_homework=homework,
                    )
                except LiveDraftUnavailable:
                    return _refuse_live_form(request)
                except (DraftConflict, IntegrityError):
                    bump_user_stamp_fast(request.user.pk)
                    return _changed_elsewhere(request, failure_page)
                bump_user_stamp_fast(request.user.pk)
            for message in error.messages:
                messages.error(request, message, extra_tags="homework")
            return _submission_validation_redirect(request, course, module, error)

        record_event(
            "homework.submitted",
            request=request,
            properties={
                "course_slug": cohort.slug,
                "homework_slug": homework.slug,
                "homework_id": homework.pk,
                "submission_id": submission.pk,
                "enrollment_id": submission.enrollment_id,
                "is_update": bool(was_update) if was_update is not None else inputs.is_update,
                "question_count": len(questions),
            },
        )
        messages.success(
            request,
            "Saved. You can update it at any point before the deadline.",
            extra_tags="homework",
        )
        return redirect(page)

    return _changed_elsewhere(request, failure_page)


def _handle_module_homework_post(
    request: HttpRequest,
    write_meta: _ModuleHomeworkWriteMeta,
) -> HttpResponse:
    if not write_meta.placements:
        raise Http404("This module sets no homework.")
    if not request.user.is_authenticated:
        return _recover_signed_out_homework(request)
    if _is_postgresql():
        return _handle_module_homework_post_postgresql(request, write_meta)

    course = write_meta.course
    module = write_meta.module
    request.private_response_required = True  # type: ignore[attr-defined]
    with coalesce_learner_invalidation():
        found = _module_homework_for_write(request, course, module, write_meta=write_meta)
        if found is None:
            raise Http404("This module sets no homework.")
        if _live_form_unavailable(request, found.homework, found.mode, course):
            return _refuse_live_form(request)
        if _answered_on_cohort_page(course, found):
            return redirect(
                "cohort_homework", course.slug, found.cohort.identifier, found.homework.slug
            )
        return _submit(request, found)


def module_homework_view(
    request: HttpRequest,
    course_slug: str,
    module_slug: str,
    homework_step: str | None = None,
) -> HttpResponse:
    if request.method != "POST":
        bundle = _module_homework_bundle(course_slug, module_slug, user=request.user)
        return _render_module_homework_get(request, bundle, homework_step=homework_step)

    with coalesce_post_shared_cache_writes():
        write_meta = _module_homework_write_meta(course_slug, module_slug)
        if write_meta is None:
            raise Http404(f"No published module named {module_slug!r}.")
        return _handle_module_homework_post(request, write_meta)


def _write_answer_mode(
    user: Any,
    placement: CohortSharedModule,
    homework: Homework,
    enrollments: ReaderEnrollments,
) -> str:
    if not user.is_authenticated:
        return PUBLIC
    cohort = placement.cohort
    accepting = homework_accepting_submissions(homework)
    self_paced_only = False
    if (
        accepting
        and cohort.delivery_mode == DeliveryMode.LIVE
        and not user.is_staff
        and cohort.pk not in enrollments.by_cohort
        and enrollments.self_paced
    ):
        from courses.services.viewer_state import viewer_registrations

        self_paced_only = not any(row.course_id == cohort.pk for row in viewer_registrations(user))
    return answer_mode(
        cohort,
        accepting=accepting,
        submitted=not accepting
        and Submission.objects.filter(homework=homework, student=user).exists(),
        self_paced_only=self_paced_only,
        wall_blocked=accepting
        and not self_paced_only
        and registration_wall_blocks_user(cohort, user),
    )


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
    request: HttpRequest,
    course: Course,
    module: SharedModule,
    *,
    write_meta: _ModuleHomeworkWriteMeta | None = None,
) -> EmbeddedHomework | None:
    user = request.user
    enrollments = reader_enrollments(user, course)
    placement: CohortSharedModule | None
    if write_meta is not None:
        if not write_meta.placements:
            return None
        live_ids = {
            cohort_id
            for cohort_id, enrollment in enrollments.by_cohort.items()
            if enrollment.course.delivery_mode == DeliveryMode.LIVE
        }
        placement = select_homework_placement(write_meta.placements, live_ids)
    else:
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
    if (
        mode not in EDITABLE_MODES
        or _answered_on_cohort_page(course, found)
        or _live_form_unavailable(request, homework, mode, course)
    ):
        return found
    assert user.pk is not None
    if mode == PRACTICE:
        found.assignment = (
            write_meta.practice_assignments_by_hw[homework.pk]
            if write_meta is not None and homework.pk in write_meta.practice_assignments_by_hw
            else practice_assignment(module, public_questions(homework))
        )
        found.draft = _reader_draft(request, found.assignment)
        return found

    full = (
        list(write_meta.full_questions_by_hw[homework.pk])
        if write_meta is not None and homework.pk in write_meta.full_questions_by_hw
        else _full_questions(homework)
    )
    found.full_questions = full
    if _post_intent(request) == "submit" and _is_postgresql():
        return found
    assignment = _live_assignment(placement, homework, full, None, enrollment)
    token = _posted_token(request)
    draft = _existing_draft(user, assignment.key) if token is not None else None
    if draft is None:
        if token is None or not _draft_form_version_matches(request, None):
            draft = _unsaved_draft(user, assignment)
        elif _post_intent(request) == "submit":
            submission = Submission.objects.filter(homework=homework, student=user).first()
            assignment = _live_assignment(placement, homework, full, submission, enrollment)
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


def _recover_signed_out_homework(request: HttpRequest) -> HttpResponse:
    request.private_response_required = True  # type: ignore[attr-defined]
    target = _return_path(request, request.path)
    if not target.startswith("/") or target.startswith("//"):
        target = request.path
    fields = {
        key: values
        for key, values in request.POST.lists()
        if key
        not in {
            "csrfmiddlewaretoken",
            "draft_token",
            "revision",
            "intent",
            "next",
            "next_step",
            "recovery_scope",
            "confirm_empty",
            "live_homework_id",
        }
    }
    response = render(
        request,
        "courses/homework_signed_out.html",
        {
            "login_url": f"{reverse('login')}?{urlencode({'next': target})}",
            "recovery": {
                "scope": request.POST.get("recovery_scope", ""),
                "path": urlsplit(target).path,
                "fields": fields,
            },
            "answer_values": [
                value
                for key, values in fields.items()
                if not key.startswith("present-")
                for value in values
                if value
            ],
        },
        status=401,
    )
    add_never_cache_headers(response)
    return response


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
    field_updates = {
        item.key: request.POST[item.key].strip()
        for item in assignment.final_fields
        if item.key in request.POST
    }
    posted_fields = (
        {
            item.key: field_updates.get(item.key, draft.final_fields.get(item.key, ""))
            for item in assignment.final_fields
        }
        if field_updates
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
        "Your draft changed before this request could save. "
        "Check the latest answers and try again.",
        extra_tags="homework",
    )
    return redirect(destination)


def _draft_saved_message(request: HttpRequest, mode: str) -> None:
    message = (
        "Draft saved. Use Review to submit your homework."
        if mode == LIVE
        else "Practice answers saved."
    )
    messages.success(request, message, extra_tags="homework")


def _live_form_unavailable(
    request: HttpRequest, homework: Homework, mode: str, course: Course
) -> bool:
    original_homework = request.POST.get("live_homework_id")
    return bool(
        original_homework
        and (
            mode != LIVE
            or original_homework != str(homework.pk)
            or not embedded_homework_enabled(course)
        )
    )


def _refuse_live_form(request: HttpRequest) -> HttpResponse:
    messages.error(request, LIVE_DRAFT_UNAVAILABLE, extra_tags="homework")
    return redirect(request.path)


def _live_homework_still_open(homework_id: int) -> bool:
    homework = (
        Homework.objects.using(router.db_for_write(Homework))
        .select_related("course")
        .filter(pk=homework_id)
        .first()
    )
    return bool(
        homework
        and homework.course.delivery_mode == DeliveryMode.LIVE
        and homework_accepting_submissions(homework)
    )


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


def _empty_confirmation(keys: Iterable[str]) -> str:
    return json.dumps(sorted(keys), separators=(",", ":"))


def _require_empty_confirmation(
    request: HttpRequest, assignment: Assignment, draft: HomeworkDraft
) -> None:
    questions = (
        assignment.questions[:-1]
        if _assignment_has_public_links(assignment)
        else assignment.questions
    )
    missing = []
    for question in questions:
        answer = draft.answers.get(question.key, "")
        if not (answer.strip() if isinstance(answer, str) else answer):
            missing.append(question.key)
    if missing and request.POST.get("confirm_empty") != _empty_confirmation(missing):
        raise ValidationError(
            "Review the unanswered questions and confirm before submitting.",
            code="confirm_empty_homework",
        )


def _submission_validation_redirect(
    request: HttpRequest, course: Course, module: SharedModule, error: ValidationError
) -> HttpResponse:
    if getattr(error, "code", None) == "confirm_empty_homework":
        return redirect(module_homework_step_path(course, module, "review"))
    return redirect(request.path)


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
        _require_empty_confirmation(request, assignment, draft)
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
        return _changed_elsewhere(request, request.path)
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
                    found.placement,
                    homework,
                    questions,
                    inputs.submission if inputs.is_update else None,
                    inputs.enrollment,
                    inputs.prior_answers,
                )
                draft = inputs.draft
                if not _draft_form_version_matches(request, draft):
                    raise DraftConflict
                if draft is None:
                    draft = _unsaved_draft(request.user, assignment)
                    draft.token = token
                original_revision = draft.revision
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
            return _changed_elsewhere(request, request.path)
        except ValidationError as error:
            if draft is not None:
                try:
                    _keep_failed_draft(draft, original_revision)
                except (DraftConflict, IntegrityError):
                    bump_learner_state(user_ids=[request.user.pk])
                    return _changed_elsewhere(request, request.path)
                bump_learner_state(user_ids=[request.user.pk])
            for message in error.messages:
                messages.error(request, message, extra_tags="homework")
            return redirect(request.path)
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
    return _changed_elsewhere(request, request.path)


def _submit(
    request: HttpRequest,
    found: EmbeddedHomework,
) -> HttpResponse:
    """Save the posted answers; with ``intent=submit``, then submit the draft once."""

    page = module_homework_path(found.course, found.module)
    failure_page = request.path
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
        return redirect(failure_page)
    if intent == "submit" and found.mode != LIVE:
        messages.error(
            request, "Practice answers are saved, never submitted.", extra_tags="homework"
        )
        return redirect(failure_page)
    if _posted_token(request) is None or not _draft_form_version_matches(request, found.draft):
        return _changed_elsewhere(request, failure_page)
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
            _draft_saved_message(request, found.mode)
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
        return _changed_elsewhere(request, failure_page)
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
        return _submission_validation_redirect(request, found.course, found.module, error)
    if isinstance(result, HttpResponse) and result.status_code not in (301, 302, 303):
        return result
    return redirect(page)


@dataclass(frozen=True)
class _DraftHomeworkMeta:
    placement: CohortSharedModule
    full_questions: list[Question]
    public_questions: list[PublicQuestion]
    live_key: str = ""
    practice_key: str = ""
    family_runs_self_paced: bool = False
    live_step_questions_with_lip: dict[str, StepQuestion] = field(default_factory=dict)
    live_step_questions_no_lip: dict[str, StepQuestion] = field(default_factory=dict)
    practice_step_questions: dict[str, StepQuestion] = field(default_factory=dict)
    practice_assignment_cached: Assignment | None = None


class _DraftHomeworkNotFound(Exception):
    pass


_DRAFT_HOMEWORK_CACHE: TieredTTLCache[tuple[int, tuple[str, ...]], _DraftHomeworkMeta] = (
    TieredTTLCache(
        "courses.homework_draft_meta",
        ttl_seconds=5.0,
        shared_ttl_seconds=300.0,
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


def _assemble_draft_homework_meta(
    placement: CohortSharedModule,
    full: list[Question],
    *,
    public: list[PublicQuestion] | None = None,
    prac_assign: Assignment | None = None,
    family_runs_self_paced: bool,
) -> _DraftHomeworkMeta:
    from courses.views.homework_steps import (
        _learning_in_public_question,
        _step_question,
        assignment_key,
    )

    module = placement.shared_module
    homework = placement.terminal_homework
    assert homework is not None
    resolved_public = (
        public
        if public is not None
        else [
            serialize_public_question(question, number)
            for number, question in enumerate(full, start=1)
        ]
    )
    live_no_lip = {q_step.key: q_step for q_step in (_step_question(q) for q in full)}
    live_with_lip = dict(live_no_lip)
    if homework.learning_in_public_cap > 0:
        lip_q = _learning_in_public_question()
        live_with_lip[lip_q.key] = lip_q
    resolved_prac = (
        prac_assign if prac_assign is not None else practice_assignment(module, resolved_public)
    )
    prac_qs = {q.key: q for q in resolved_prac.questions}
    return _DraftHomeworkMeta(
        placement=placement,
        full_questions=full,
        public_questions=resolved_public,
        live_key=assignment_key(homework),
        practice_key=resolved_prac.key,
        family_runs_self_paced=family_runs_self_paced,
        live_step_questions_with_lip=live_with_lip,
        live_step_questions_no_lip=live_no_lip,
        practice_step_questions=prac_qs,
        practice_assignment_cached=resolved_prac,
    )


def _compute_draft_homework_meta(homework_id: int) -> _DraftHomeworkMeta:
    self_paced_qs = Cohort.objects.filter(
        course_id=OuterRef("shared_module__curriculum__course_id"),
        delivery_mode=DeliveryMode.SELF_PACED,
    )
    placement = (
        CohortSharedModule.objects.filter(terminal_homework_id=homework_id)
        .select_related(
            "cohort",
            "terminal_homework",
            "shared_module",
            "shared_module__curriculum__course",
        )
        .annotate(_family_runs_self_paced=Exists(self_paced_qs))
        .first()
    )
    if placement is None or placement.terminal_homework is None:
        raise _DraftHomeworkNotFound
    course = placement.shared_module.curriculum.course
    homework = placement.terminal_homework
    if placement.cohort.course_id == course.pk:
        placement.cohort.course = course
    if homework.course_id == placement.cohort_id:
        homework.course = placement.cohort
    full = list(Question.objects.filter(homework_id=homework_id).order_by("id"))
    family_sp = bool(getattr(placement, "_family_runs_self_paced", False))
    return _assemble_draft_homework_meta(
        placement,
        full,
        family_runs_self_paced=family_sp,
    )


def _draft_homework_meta(homework_id: int) -> _DraftHomeworkMeta | None:
    cache_key = (homework_id, _savepoint_scope())
    try:
        return tiered_get_or_compute_deferred(
            _DRAFT_HOMEWORK_CACHE,
            cache_key,
            lambda: _compute_draft_homework_meta(homework_id),
            require_current_generation=True,
        )
    except _DraftHomeworkNotFound:
        return None


def _draft_homework_meta_from_json(raw_value: Any) -> _DraftHomeworkMeta | None:
    from django.utils.dateparse import parse_date, parse_datetime

    raw = _decode_json_value(raw_value)
    if not isinstance(raw, dict):
        return None
    course_uuid = uuid.UUID(str(raw["course_id"]))
    course = Course(
        id=course_uuid,
        slug=raw["course_slug"],
        title=raw["course_title"],
        visible=bool(raw["course_visible"]),
        embedded_homework=bool(raw["embedded_homework"]),
    )
    course._state.adding = False
    course._state.db = "default"

    curriculum = SharedCurriculum(
        id=int(raw["curriculum_id"]),
        course_id=course_uuid,
    )
    curriculum._state.adding = False
    curriculum._state.db = "default"
    SharedCurriculum.course.field.set_cached_value(curriculum, course)

    retired_raw = raw.get("module_retired_at")
    module = SharedModule(
        id=int(raw["module_id"]),
        curriculum_id=curriculum.pk,
        slug=raw["module_slug"],
        title=raw["module_title"],
        position=int(raw["module_position"]),
        published=bool(raw["module_published"]),
        retired_at=parse_datetime(retired_raw) if isinstance(retired_raw, str) else retired_raw,
    )
    module._state.adding = False
    module._state.db = "default"
    SharedModule.curriculum.field.set_cached_value(module, curriculum)

    s_date = raw.get("cohort_start_date")
    e_date = raw.get("cohort_end_date")
    cohort = Cohort(
        id=int(raw["cohort_id"]),
        course_id=course_uuid,
        slug=raw["cohort_slug"],
        title=raw["cohort_title"],
        identifier=raw["cohort_identifier"],
        year=int(raw["cohort_year"]),
        delivery_mode=raw["delivery_mode"],
        curriculum_format=raw["curriculum_format"],
        visible=bool(raw["cohort_visible"]),
        finished=bool(raw["cohort_finished"]),
        start_date=parse_date(s_date) if isinstance(s_date, str) else s_date,
        end_date=parse_date(e_date) if isinstance(e_date, str) else e_date,
        requires_registration_approval=bool(raw["requires_approval"]),
        homework_problems_comments_field=bool(raw["problems_comments_field"]),
    )
    cohort._state.adding = False
    cohort._state.db = "default"
    Cohort.course.field.set_cached_value(cohort, course)

    due_raw = raw.get("hw_due_date")
    parsed_hw_due = (
        (parse_datetime(due_raw) or timezone.now())
        if isinstance(due_raw, str)
        else (due_raw or timezone.now())
    )
    homework = Homework(
        id=int(raw["homework_id"]),
        course_id=cohort.pk,
        slug=raw["hw_slug"],
        title=raw["hw_title"],
        state=raw["hw_state"],
        due_date=parsed_hw_due,
        starts_at=parse_datetime(raw["hw_starts_at"]) if raw.get("hw_starts_at") else None,
        learning_in_public_cap=int(raw["lip_cap"]),
        homework_url_field=bool(raw["hw_url_field"]),
        time_spent_lectures_field=bool(raw["lectures_field"]),
        time_spent_homework_field=bool(raw["homework_field"]),
        faq_contribution_field=bool(raw["faq_field"]),
    )
    homework._state.adding = False
    homework._state.db = "default"
    Homework.course.field.set_cached_value(homework, cohort)

    placement = CohortSharedModule(
        id=int(raw["placement_id"]),
        cohort_id=cohort.pk,
        shared_module_id=module.pk,
        position=int(raw["placement_position"]),
        terminal_homework_id=homework.pk,
    )
    placement._state.adding = False
    placement._state.db = "default"
    CohortSharedModule.cohort.field.set_cached_value(placement, cohort)
    CohortSharedModule.shared_module.field.set_cached_value(placement, module)
    CohortSharedModule.terminal_homework.field.set_cached_value(placement, homework)

    full: list[Question] = []
    for q_raw in _decode_json_value(raw.get("questions_json")) or ():
        q = Question(
            id=int(q_raw["id"]),
            homework_id=homework.pk,
            text=q_raw.get("text") or "",
            question_type=q_raw["question_type"],
            answer_type=q_raw.get("answer_type"),
            possible_answers=q_raw.get("possible_answers"),
            source_question_id=q_raw.get("source_question_id"),
            source_option_ids=_decode_json_value(q_raw.get("source_option_ids")),
            scores_for_correct_answer=int(q_raw.get("scores_for_correct_answer") or 0),
            lesson_id=q_raw.get("lesson_id"),
        )
        q._state.adding = False
        q._state.db = "default"
        Question.homework.field.set_cached_value(q, homework)
        full.append(q)

    return _assemble_draft_homework_meta(
        placement,
        full,
        family_runs_self_paced=bool(raw.get("family_runs_self_paced")),
    )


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

    mode = answer_mode(
        cohort,
        accepting=accepting,
        submitted=bool(row.get("_has_submission")),
        self_paced_only=(
            not user.is_staff
            and enrollment is None
            and bool(row.get("_has_self_paced"))
            and not row.get("_has_cohort_reg")
        ),
        wall_blocked=bool(
            cohort.requires_registration_approval
            and not user.is_staff
            and (not email or not row.get("_wall_approved"))
        ),
    )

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


def _pg_live_homework_guard(
    quote: Callable[[str], str], homework: Homework
) -> tuple[str, list[Any]]:
    """Check availability on the primary in the same statement as a draft write."""
    from community_base.coursework.deadline_policy import DEADLINE_GRACE, get_deadline_start_at

    start = get_deadline_start_at()
    deadline_guard = ""
    params: list[Any] = [homework.pk, HomeworkState.OPEN.value, DeliveryMode.LIVE]
    if start is not None:
        deadline_guard = ' AND NOT (hw."due_date" >= %s AND hw."due_date" <= %s)'
        params.extend([start, timezone.now() - DEADLINE_GRACE])
    return (
        f"EXISTS (SELECT 1 FROM {quote(Homework._meta.db_table)} hw "
        f'JOIN {quote(Cohort._meta.db_table)} co ON co."id" = hw."course_id" '
        'WHERE hw."id" = %s AND hw."state" = %s AND co."delivery_mode" = %s'
        f"{deadline_guard})",
        params,
    )


def _pg_try_single_statement_autosave(
    request: HttpRequest,
    meta: _DraftHomeworkMeta,
    *,
    question_key_str: str,
    revision: int,
    token: uuid.UUID,
) -> int | None:
    """Save one draft answer on PostgreSQL in 1 primary query with inline eligibility guards.

    Raise DraftConflict for a confirmed token or revision mismatch. Otherwise
    return the persisted revision on success or ``None`` on an unclassified miss
    (falling back to ``_load_draft_autosave_user_state`` to
    classify 403/404/409 or seed from an existing live ``Submission``).
    """

    from community_base.homework_steps.services import MAX_ANSWER_BYTES
    from django.db import connections

    from course_management.mail_payloads import normalized_user_email

    placement = meta.placement
    course = placement.shared_module.curriculum.course
    cohort = placement.cohort
    homework = placement.terminal_homework
    assert homework is not None
    user = request.user
    assert user.pk is not None
    is_staff = bool(getattr(user, "is_staff", False))
    email = normalized_user_email(user)
    accepting = homework_accepting_submissions(homework)

    primary = router.db_for_write(HomeworkDraft)
    conn = connections[primary]
    quote = conn.ops.quote_name
    table = quote(HomeworkDraft._meta.db_table)
    sub_table = quote(Submission._meta.db_table)
    enr_table = quote(Enrollment._meta.db_table)
    cohort_table = quote(Cohort._meta.db_table)
    reg_table = quote(CourseRegistration._meta.db_table)

    # Resolve candidate StepQuestion and SQL target assignment_key + eligibility predicate.
    key_sql = "%s"
    key_params: list[Any] = []
    guard_clauses: list[str] = []
    guard_params: list[Any] = []
    candidate_question: StepQuestion | None = None
    may_target_live = False

    if not accepting:
        candidate_question = meta.practice_step_questions.get(question_key_str)
        if candidate_question is None:
            return None
        key_params.append(meta.practice_key)
        guard_clauses.append(
            f'NOT EXISTS (SELECT 1 FROM {sub_table} WHERE "homework_id" = %s AND "student_id" = %s)'
        )
        guard_params.extend([homework.pk, user.pk])
    elif cohort.delivery_mode != DeliveryMode.LIVE:
        candidate_question = meta.practice_step_questions.get(question_key_str)
        if candidate_question is None:
            return None
        key_params.append(meta.practice_key)
    else:
        embedded_ok = embedded_homework_enabled(course)
        is_lip_q = question_key_str == LEARNING_IN_PUBLIC_KEY
        candidate_question = (
            meta.live_step_questions_with_lip.get(question_key_str)
            if embedded_ok
            else meta.practice_step_questions.get(question_key_str)
        )
        if candidate_question is None:
            return None

        check_sp = meta.family_runs_self_paced and not is_staff
        needs_wall = cohort.requires_registration_approval and not is_staff

        if needs_wall and not email and not check_sp:
            return None
        if not embedded_ok and not check_sp:
            return None

        sp_sql = "FALSE"
        sp_params: list[Any] = []
        if check_sp:
            reg_cond = '("user_id" = %s OR "email_normalized" = %s)' if email else '"user_id" = %s'
            reg_vals: list[Any] = [user.pk, email] if email else [user.pk]
            sp_sql = (
                f"(NOT EXISTS (SELECT 1 FROM {enr_table} "
                'WHERE "student_id" = %s AND "course_id" = %s) '
                f"AND EXISTS (SELECT 1 FROM {enr_table} e "
                f'INNER JOIN {cohort_table} c ON c."id" = e."course_id" '
                'WHERE e."student_id" = %s AND c."course_id" = %s AND c."delivery_mode" = %s) '
                f"AND NOT EXISTS (SELECT 1 FROM {reg_table} "
                f'WHERE "course_id" = %s AND {reg_cond}))'
            )
            sp_params = [
                user.pk,
                cohort.pk,
                user.pk,
                course.pk,
                DeliveryMode.SELF_PACED,
                cohort.pk,
                *reg_vals,
            ]

        wall_sql = "TRUE"
        wall_params: list[Any] = []
        if needs_wall:
            if email:
                wall_sql = (
                    f"EXISTS (SELECT 1 FROM {reg_table} "
                    'WHERE "course_id" = %s AND "email_normalized" = %s AND "status" = %s)'
                )
                wall_params = [cohort.pk, email, CourseRegistration.Status.APPROVED]
            else:
                wall_sql = "FALSE"

        if is_lip_q:
            # Learning-in-public exists only in embedded LIVE mode when not disabled.
            if not embedded_ok or homework.learning_in_public_cap <= 0:
                return None
            may_target_live = True
            key_params.append(meta.live_key)
            if check_sp:
                guard_clauses.append(f"NOT {sp_sql}")
                guard_params.extend(sp_params)
            if needs_wall:
                guard_clauses.append(wall_sql)
                guard_params.extend(wall_params)
            guard_clauses.append(
                f"NOT EXISTS (SELECT 1 FROM {enr_table} "
                'WHERE "student_id" = %s AND "course_id" = %s '
                'AND "disable_learning_in_public" = TRUE)'
            )
            guard_params.extend([user.pk, cohort.pk])
        elif not embedded_ok:
            # Only self-paced practice readers may save here when embedded_homework is off.
            key_params.append(meta.practice_key)
            guard_clauses.append(sp_sql)
            guard_params.extend(sp_params)
        elif not check_sp:
            may_target_live = True
            key_params.append(meta.live_key)
            if needs_wall:
                guard_clauses.append(wall_sql)
                guard_params.extend(wall_params)
        else:
            may_target_live = True
            key_sql = f"(CASE WHEN {sp_sql} THEN %s ELSE %s END)"
            key_params.extend([*sp_params, meta.practice_key, meta.live_key])
            if needs_wall:
                guard_clauses.append(f"({sp_sql} OR {wall_sql})")
                guard_params.extend([*sp_params, *wall_params])

    answer: list[str] | str = (
        request.POST.getlist("answer")
        if candidate_question.type == "checkbox"
        else request.POST.get("answer", "")
    )
    try:
        validate_answer(candidate_question, answer)
    except ValidationError:
        return None

    saved_at = timezone.now()
    prior_wrote = request_has_written()

    # Resolve the assignment once for the write and (only on a miss) the
    # conflict check. Never classify an unauthorized assignment as stale.
    guard = " AND ".join(guard_clauses) or "TRUE"
    availability_sql = "TRUE"
    availability_params: list[Any] = []
    expects_live = bool(request.POST.get("live_homework_id"))
    if may_target_live:
        live_guard, live_params = _pg_live_homework_guard(quote, homework)
        operator = "=" if expects_live else "!="
        conjunction = "AND" if expects_live else "OR"
        availability_sql = f"(target_key {operator} %s {conjunction} {live_guard})"
        availability_params = [meta.live_key, *live_params]
    elif expects_live:
        raise LiveDraftUnavailable
    target = (
        f"WITH target AS (SELECT {key_sql}::text AS target_key, ({guard}) AS eligible), "
        f"availability AS (SELECT *, {availability_sql} AS available FROM target), "
        "guarded AS (SELECT target_key, available, eligible AND available AS can_write "
        "FROM availability), "
    )
    if revision == 0:
        initial_answers = {} if answer in ("", []) else {question_key_str: answer}
        initial_answers_json = json.dumps(initial_answers, ensure_ascii=False)
        if len(json.dumps({"answers": initial_answers, "final_fields": {}}).encode("utf-8")) > (
            MAX_ANSWER_BYTES
        ):
            return None
        if answer in ("", []):
            conflict_answers_expr = f'{table}."answers" - %s'
            conflict_answer_params: list[Any] = [question_key_str]
        else:
            conflict_answers_expr = f'{table}."answers" || %s::jsonb'
            conflict_answer_params = [json.dumps({question_key_str: answer}, ensure_ascii=False)]

        where_sql = " FROM guarded WHERE can_write"
        insert_guard_params: list[Any] = []
        if may_target_live:
            where_sql += (
                f" AND (target_key != %s OR NOT EXISTS (SELECT 1 FROM {sub_table} "
                'WHERE "homework_id" = %s AND "student_id" = %s))'
            )
            insert_guard_params.extend([meta.live_key, homework.pk, user.pk])

        sql = (
            f"INSERT INTO {table} "
            '("user_id", "assignment_key", "answers", "final_fields", '
            '"token", "revision", "saved_at") '
            f"SELECT %s, target_key, %s::jsonb, '{{}}'::jsonb, %s::uuid, 1, %s{where_sql} "
            'ON CONFLICT ("user_id", "assignment_key") DO UPDATE SET '
            f'"answers" = {conflict_answers_expr}, '
            '"revision" = 1, '
            '"saved_at" = EXCLUDED."saved_at" '
            f'WHERE {table}."token" = EXCLUDED."token" AND {table}."revision" = 0 '
            f"AND octet_length(jsonb_build_object('answers', {conflict_answers_expr}, "
            f"'final_fields', {table}.\"final_fields\")::text) <= %s "
            "RETURNING revision, pg_current_wal_insert_lsn()::text AS lsn"
        )
        params = [
            user.pk,
            initial_answers_json,
            str(token),
            saved_at,
            *insert_guard_params,
            *conflict_answer_params,
            *conflict_answer_params,
            MAX_ANSWER_BYTES,
        ]
    else:
        if answer in ("", []):
            new_answers_expr = "answers - %s"
            answer_params = [question_key_str]
        else:
            new_answers_expr = "answers || %s::jsonb"
            answer_params = [json.dumps({question_key_str: answer}, ensure_ascii=False)]
        sql = (
            f"UPDATE {table} "
            f"SET answers = {new_answers_expr}, revision = revision + 1, saved_at = %s "
            "FROM guarded WHERE can_write AND user_id = %s AND assignment_key = target_key "
            "AND token = %s::uuid AND revision = %s "
            f"AND octet_length(jsonb_build_object('answers', {new_answers_expr}, "
            f"'final_fields', final_fields)::text) <= %s "
            "RETURNING revision, pg_current_wal_insert_lsn()::text AS lsn"
        )
        params = [
            *answer_params,
            saved_at,
            user.pk,
            str(token),
            revision,
            *answer_params,
            MAX_ANSWER_BYTES,
        ]

    sql = (
        target + f"written AS ({sql}) "
        "SELECT revision, lsn, FALSE, TRUE FROM written UNION ALL "
        "SELECT NULL, NULL, FALSE, FALSE FROM guarded WHERE NOT available UNION ALL "
        "SELECT NULL, NULL, TRUE, TRUE WHERE NOT EXISTS (SELECT 1 FROM written) "
        f"AND EXISTS (SELECT 1 FROM guarded g JOIN {table} d ON d.assignment_key = g.target_key "
        "WHERE g.can_write AND d.user_id = %s AND (d.token <> %s::uuid OR d.revision <> %s))"
    )
    params = [
        *key_params,
        *guard_params,
        *availability_params,
        *params,
        user.pk,
        str(token),
        revision,
    ]
    with conn.cursor() as cursor:
        cursor.execute(sql, params)
        row = cursor.fetchone()
    if row is None or row[2] or not row[3]:
        if not prior_wrote:
            _wrote_in_request.set(False)
        if row is not None:
            if not row[3]:
                raise LiveDraftUnavailable
            raise DraftConflict
        return None
    note_primary_autocommit_lsn(conn, row[1])
    return int(row[0])


def _pg_try_cold_single_statement_autosave(
    request: HttpRequest,
    homework_id: int,
    *,
    question_key_str: str,
    revision: int,
    token: uuid.UUID,
) -> tuple[int | None, _DraftHomeworkMeta | None, bool]:
    """Cold-cache PostgreSQL autosave: resolve metadata, guard, and write draft in 1 primary CTE.

    Raise DraftConflict for a confirmed mismatch. Otherwise return
    ``(saved_revision, meta, found_homework)`` to populate the metadata cache
    without a separate lookup.
    """

    from community_base.coursework.deadline_policy import DEADLINE_GRACE, get_deadline_start_at
    from community_base.homework_steps.services import MAX_ANSWER_BYTES, MAX_TEXT
    from django.db import connections

    from course_management.mail_payloads import normalized_user_email

    user = request.user
    assert user.pk is not None
    is_staff = bool(getattr(user, "is_staff", False))
    email = normalized_user_email(user)
    deadline_start = get_deadline_start_at()
    now = timezone.now()
    due_cutoff = now - DEADLINE_GRACE

    raw_scalar = request.POST.get("answer", "")
    raw_list = request.POST.getlist("answer")
    scalar_len_ok = len(raw_scalar) <= MAX_TEXT
    cb_unique_ok = len(set(raw_list)) == len(raw_list)
    scalar_patch_json = (
        "{}" if raw_scalar == "" else json.dumps({question_key_str: raw_scalar}, ensure_ascii=False)
    )
    list_patch_json = (
        "{}" if not raw_list else json.dumps({question_key_str: raw_list}, ensure_ascii=False)
    )
    is_lip_q = question_key_str == LEARNING_IN_PUBLIC_KEY

    primary = router.db_for_write(HomeworkDraft)
    conn = connections[primary]
    quote = conn.ops.quote_name
    draft_table = quote(HomeworkDraft._meta.db_table)
    csm_table = quote(CohortSharedModule._meta.db_table)
    cohort_table = quote(Cohort._meta.db_table)
    hw_table = quote(Homework._meta.db_table)
    sm_table = quote(SharedModule._meta.db_table)
    sc_table = quote(SharedCurriculum._meta.db_table)
    course_table = quote(Course._meta.db_table)
    q_table = quote(Question._meta.db_table)
    sub_table = quote(Submission._meta.db_table)
    enr_table = quote(Enrollment._meta.db_table)
    reg_table = quote(CourseRegistration._meta.db_table)

    accepting_sql = (
        "hm.hw_state = %(open_state)s"
        if deadline_start is None
        else (
            "(hm.hw_state = %(open_state)s AND (hm.delivery_mode != %(live_delivery)s "
            "OR NOT (hm.hw_due_date >= %(deadline_start)s AND hm.hw_due_date <= %(due_cutoff)s)))"
        )
    )
    if is_staff:
        sp_sql = "FALSE"
        wall_sql = "TRUE"
    else:
        reg_cond = (
            '("user_id" = %(user_id)s OR "email_normalized" = %(email)s)'
            if email
            else '"user_id" = %(user_id)s'
        )
        sp_sql = (
            "(hm.family_runs_self_paced "
            f"AND NOT EXISTS (SELECT 1 FROM {enr_table} "
            'WHERE "student_id" = %(user_id)s AND "course_id" = hm.cohort_id) '
            f"AND EXISTS (SELECT 1 FROM {enr_table} e "
            f'INNER JOIN {cohort_table} c ON c."id" = e."course_id" '
            'WHERE e."student_id" = %(user_id)s AND c."course_id" = hm.course_id '
            'AND c."delivery_mode" = %(sp_delivery)s) '
            f"AND NOT EXISTS (SELECT 1 FROM {reg_table} "
            f'WHERE "course_id" = hm.cohort_id AND {reg_cond}))'
        )
        if email:
            wall_sql = (
                "(NOT hm.requires_approval "
                f"OR EXISTS (SELECT 1 FROM {reg_table} "
                'WHERE "course_id" = hm.cohort_id AND "email_normalized" = %(email)s '
                'AND "status" = %(approved_status)s))'
            )
        else:
            wall_sql = "(NOT hm.requires_approval)"

    if is_lip_q:
        question_cte_sql = "matched_q AS (SELECT NULL::varchar AS question_type WHERE FALSE)"
        answer_valid_sql = (
            "(m.is_live_embedded AND hm.lip_cap > 0 AND %(scalar_len_ok)s "
            f"AND NOT EXISTS (SELECT 1 FROM {enr_table} "
            'WHERE "student_id" = %(user_id)s AND "course_id" = hm.cohort_id '
            'AND "disable_learning_in_public" = TRUE))'
        )
        is_empty_sql = "(%(raw_scalar)s = '')"
        patch_json_sql = "%(scalar_patch_json)s::jsonb"
    else:
        allowed_opts_sql = (
            "CASE "
            "WHEN COALESCE(q.\"possible_answers\", '') = '' THEN ARRAY[]::text[] "
            'WHEN q."source_option_ids" IS NOT NULL '
            "AND jsonb_typeof(q.\"source_option_ids\") = 'array' THEN ARRAY("
            'SELECT q."source_option_ids"->>(idx - 1) '
            "FROM generate_series("
            "1, cardinality(string_to_array(q.\"possible_answers\", E'\\n'))"
            ") AS idx) "
            "ELSE ARRAY("
            "SELECT idx::text "
            "FROM generate_series("
            "1, cardinality(string_to_array(q.\"possible_answers\", E'\\n'))"
            ") AS idx) "
            "END"
        )
        question_cte_sql = (
            "matched_q AS ("
            f'SELECT q."question_type", {allowed_opts_sql} AS allowed_opts '
            f'FROM hw_meta hm INNER JOIN {q_table} q ON q."homework_id" = hm.homework_id '
            "WHERE COALESCE(NULLIF(q.\"source_question_id\", ''), 'q-' || q.\"id\"::text) "
            '= %(q_key)s ORDER BY q."id" ASC LIMIT 1)'
        )
        answer_valid_sql = (
            "COALESCE((SELECT CASE "
            "WHEN mq.\"question_type\" IN ('FF', 'FL') THEN %(scalar_len_ok)s "
            "WHEN mq.\"question_type\" = 'MC' THEN "
            "(%(raw_scalar)s = '' OR %(raw_scalar)s = ANY(mq.allowed_opts)) "
            "WHEN mq.\"question_type\" = 'CB' THEN "
            "(%(cb_unique_ok)s AND %(raw_list)s::text[] <@ mq.allowed_opts) "
            "ELSE FALSE END FROM matched_q mq), FALSE)"
        )
        is_empty_sql = (
            "COALESCE((SELECT CASE WHEN mq.\"question_type\" = 'CB' "
            "THEN %(list_is_empty)s ELSE (%(raw_scalar)s = '') END "
            "FROM matched_q mq), TRUE)"
        )
        patch_json_sql = (
            "COALESCE((SELECT CASE WHEN mq.\"question_type\" = 'CB' "
            "THEN %(list_patch_json)s::jsonb ELSE %(scalar_patch_json)s::jsonb END "
            "FROM matched_q mq), '{}'::jsonb)"
        )

    if revision == 0:
        rev0_live_sub_guard = (
            f"(NOT m.is_live_embedded OR NOT EXISTS (SELECT 1 FROM {sub_table} "
            'WHERE "homework_id" = hm.homework_id AND "student_id" = %(user_id)s))'
        )
        conflict_expr = (
            "CASE WHEN EXCLUDED.\"answers\" = '{}'::jsonb "
            f'THEN {draft_table}."answers" - %(q_key)s '
            f'ELSE {draft_table}."answers" || EXCLUDED."answers" END'
        )
        written_cte_sql = (
            f"written AS (INSERT INTO {draft_table} "
            '("user_id", "assignment_key", "answers", "final_fields", '
            '"token", "revision", "saved_at") '
            "SELECT %(user_id)s, g.target_key, "
            "CASE WHEN g.is_empty_answer THEN '{}'::jsonb ELSE g.patch_json END, "
            "'{}'::jsonb, %(token)s::uuid, 1, %(saved_at)s "
            "FROM guarded g "
            "WHERE g.can_write "
            "AND octet_length(jsonb_build_object('answers', "
            "CASE WHEN g.is_empty_answer THEN '{}'::jsonb ELSE g.patch_json END, "
            "'final_fields', '{}'::jsonb)::text) <= %(max_bytes)s "
            'ON CONFLICT ("user_id", "assignment_key") DO UPDATE SET '
            f'"answers" = {conflict_expr}, '
            '"revision" = 1, '
            '"saved_at" = EXCLUDED."saved_at" '
            f'WHERE {draft_table}."token" = EXCLUDED."token" AND {draft_table}."revision" = 0 '
            f"AND octet_length(jsonb_build_object('answers', {conflict_expr}, "
            f"'final_fields', {draft_table}.\"final_fields\")::text) <= %(max_bytes)s "
            "RETURNING revision)"
        )
    else:
        rev0_live_sub_guard = "TRUE"
        next_answers_expr = (
            'CASE WHEN g.is_empty_answer THEN d."answers" - %(q_key)s '
            'ELSE d."answers" || g.patch_json END'
        )
        written_cte_sql = (
            f"written AS (UPDATE {draft_table} AS d "
            f'SET "answers" = {next_answers_expr}, '
            '"revision" = d."revision" + 1, "saved_at" = %(saved_at)s '
            "FROM guarded g "
            'WHERE g.can_write AND d."user_id" = %(user_id)s '
            'AND d."assignment_key" = g.target_key '
            'AND d."token" = %(token)s::uuid AND d."revision" = %(revision)s '
            f"AND octet_length(jsonb_build_object('answers', {next_answers_expr}, "
            "'final_fields', d.\"final_fields\")::text) <= %(max_bytes)s "
            'RETURNING d."revision")'
        )

    sql = (
        "WITH hw_meta AS ("
        'SELECT csm."id" AS placement_id, csm."cohort_id" AS cohort_id, '
        'csm."shared_module_id" AS module_id, csm."position" AS placement_position, '
        'csm."terminal_homework_id" AS homework_id, '
        'co."course_id" AS course_id, co."slug" AS cohort_slug, co."title" AS cohort_title, '
        'co."identifier" AS cohort_identifier, co."year" AS cohort_year, '
        'co."delivery_mode" AS delivery_mode, co."curriculum_format" AS curriculum_format, '
        'co."visible" AS cohort_visible, co."finished" AS cohort_finished, '
        'co."start_date" AS cohort_start_date, co."end_date" AS cohort_end_date, '
        'co."requires_registration_approval" AS requires_approval, '
        'co."homework_problems_comments_field" AS problems_comments_field, '
        'hw."slug" AS hw_slug, hw."title" AS hw_title, hw."state" AS hw_state, '
        'hw."due_date" AS hw_due_date, hw."starts_at" AS hw_starts_at, '
        'hw."learning_in_public_cap" AS lip_cap, '
        'hw."homework_url_field" AS hw_url_field, '
        'hw."time_spent_lectures_field" AS lectures_field, '
        'hw."time_spent_homework_field" AS homework_field, '
        'hw."faq_contribution_field" AS faq_field, '
        'sm."curriculum_id" AS curriculum_id, sm."slug" AS module_slug, '
        'sm."title" AS module_title, sm."position" AS module_position, '
        'sm."published" AS module_published, sm."retired_at" AS module_retired_at, '
        'cf."slug" AS course_slug, cf."title" AS course_title, '
        'cf."visible" AS course_visible, cf."embedded_homework" AS embedded_homework, '
        f"EXISTS (SELECT 1 FROM {cohort_table} spc "
        'WHERE spc."course_id" = sc."course_id" AND spc."delivery_mode" = %(sp_delivery)s) '
        "AS family_runs_self_paced, "
        "COALESCE((SELECT jsonb_agg(jsonb_build_object("
        "'id', q.\"id\", 'homework_id', q.\"homework_id\", 'text', q.\"text\", "
        "'question_type', q.\"question_type\", 'answer_type', q.\"answer_type\", "
        "'possible_answers', q.\"possible_answers\", "
        "'source_question_id', q.\"source_question_id\", "
        "'source_option_ids', q.\"source_option_ids\", "
        "'scores_for_correct_answer', q.\"scores_for_correct_answer\", "
        "'lesson_id', q.\"lesson_id\""
        f') ORDER BY q."id" ASC) FROM {q_table} q WHERE q."homework_id" = hw."id"), '
        "'[]'::jsonb) AS questions_json "
        f"FROM {csm_table} csm "
        f'INNER JOIN {cohort_table} co ON co."id" = csm."cohort_id" '
        f'INNER JOIN {hw_table} hw ON hw."id" = csm."terminal_homework_id" '
        f'INNER JOIN {sm_table} sm ON sm."id" = csm."shared_module_id" '
        f'INNER JOIN {sc_table} sc ON sc."id" = sm."curriculum_id" '
        f'INNER JOIN {course_table} cf ON cf."id" = sc."course_id" '
        'WHERE csm."terminal_homework_id" = %(homework_id)s '
        'ORDER BY csm."position" ASC, csm."id" ASC LIMIT 1), '
        # Prevent inlining the enrollment and registration checks at every mode use.
        "modes AS MATERIALIZED ("
        "SELECT hm.homework_id, "
        "('dtc:cohort:' || hm.cohort_id::text || ':homework:' || hm.homework_id::text) "
        "AS live_key, "
        "('dtc:practice:module:' || hm.module_id::text) AS practice_key, "
        "CASE "
        f"WHEN NOT ({accepting_sql}) THEN "
        f"CASE WHEN EXISTS (SELECT 1 FROM {sub_table} "
        'WHERE "homework_id" = hm.homework_id AND "student_id" = %(user_id)s) '
        "THEN 'submitted' ELSE 'practice' END "
        "WHEN hm.delivery_mode != %(live_delivery)s THEN 'practice' "
        f"WHEN {sp_sql} THEN 'practice' "
        f"WHEN NOT {wall_sql} THEN 'blocked' "
        "ELSE 'live' END AS mode, "
        "hm.embedded_homework "
        "FROM hw_meta hm), "
        "mode_flags AS ("
        "SELECT m.*, (m.mode = 'live' AND m.embedded_homework) AS is_live_embedded "
        "FROM modes m), "
        f"{question_cte_sql}, "
        "guarded AS ("
        "SELECT "
        "CASE WHEN m.is_live_embedded THEN m.live_key ELSE m.practice_key END AS target_key, "
        "((m.is_live_embedded OR m.mode = 'practice') "
        "AND (NOT %(expects_live)s OR m.is_live_embedded) "
        f"AND {answer_valid_sql} AND {rev0_live_sub_guard}) AS can_write, "
        f"{is_empty_sql} AS is_empty_answer, "
        f"{patch_json_sql} AS patch_json "
        "FROM hw_meta hm CROSS JOIN mode_flags m), "
        f"{written_cte_sql} "
        "SELECT "
        "(SELECT revision FROM written), "
        "CASE WHEN EXISTS (SELECT 1 FROM written) "
        "THEN pg_current_wal_insert_lsn()::text ELSE NULL END, "
        "(SELECT to_jsonb(hm) FROM hw_meta hm), "
        "CASE WHEN NOT EXISTS (SELECT 1 FROM written) THEN EXISTS ("
        f"SELECT 1 FROM guarded g JOIN {draft_table} d ON d.assignment_key = g.target_key "
        "WHERE g.can_write AND d.user_id = %(user_id)s AND "
        "(d.token <> %(token)s::uuid OR d.revision <> %(revision)s)) ELSE FALSE END, "
        "(SELECT is_live_embedded FROM mode_flags)"
    )

    params: dict[str, Any] = {
        "homework_id": homework_id,
        "user_id": user.pk,
        "email": email,
        "open_state": HomeworkState.OPEN.value,
        "live_delivery": DeliveryMode.LIVE,
        "sp_delivery": DeliveryMode.SELF_PACED,
        "approved_status": CourseRegistration.Status.APPROVED,
        "deadline_start": deadline_start,
        "due_cutoff": due_cutoff,
        "expects_live": bool(request.POST.get("live_homework_id")),
        "q_key": question_key_str,
        "raw_scalar": raw_scalar,
        "raw_list": raw_list,
        "scalar_len_ok": scalar_len_ok,
        "cb_unique_ok": cb_unique_ok,
        "list_is_empty": len(raw_list) == 0,
        "scalar_patch_json": scalar_patch_json,
        "list_patch_json": list_patch_json,
        "token": str(token),
        "revision": revision,
        "saved_at": now,
        "max_bytes": MAX_ANSWER_BYTES,
    }

    prior_wrote = request_has_written()
    with conn.cursor() as cursor:
        cursor.execute(sql, params)
        row = cursor.fetchone()
    if row is None or row[2] is None:
        if not prior_wrote:
            _wrote_in_request.set(False)
        return None, None, False
    saved_rev, insert_lsn, raw_meta, stale, is_live_embedded = row
    if params["expects_live"] and not is_live_embedded:
        if not prior_wrote:
            _wrote_in_request.set(False)
        raise LiveDraftUnavailable
    if stale:
        if not prior_wrote:
            _wrote_in_request.set(False)
        raise DraftConflict
    meta = _draft_homework_meta_from_json(raw_meta)
    if saved_rev is None:
        if not prior_wrote:
            _wrote_in_request.set(False)
        return None, meta, True
    note_primary_autocommit_lsn(conn, insert_lsn)
    return int(saved_rev), meta, True


@require_POST
def save_embedded_answer(request: HttpRequest, homework_id: int, question_key: str) -> JsonResponse:
    """Autosave exactly one answer at the caller's draft revision (AISL's endpoint)."""

    if not request.user.is_authenticated:
        return JsonResponse({"error": "Authentication required"}, status=401)

    with coalesce_post_shared_cache_writes():
        try:
            if request.POST.get("live_homework_id") not in (None, "", str(homework_id)):
                raise LiveDraftUnavailable
            return _save_embedded_answer_impl(request, homework_id, question_key)
        except LiveDraftUnavailable:
            return JsonResponse(
                {"error": LIVE_DRAFT_UNAVAILABLE, "code": "live_draft_unavailable"}, status=403
            )
        except DraftConflict:
            return JsonResponse({"error": "Draft changed. Reload and try again."}, status=409)


def _save_embedded_answer_impl(
    request: HttpRequest, homework_id: int, question_key: str
) -> JsonResponse:
    from courses.views.homework_steps import assignment_key

    raw_revision = request.POST.get("revision", "")
    token = _posted_token(request)
    parsed_revision: int | None = None
    try:
        candidate_rev = int(raw_revision)
        if candidate_rev >= 0:
            parsed_revision = candidate_rev
    except ValueError:
        parsed_revision = None

    cache_key = (homework_id, _savepoint_scope())
    hit, cached_meta, generation, entry_key = peek_tiered_cache(
        _DRAFT_HOMEWORK_CACHE, cache_key, require_current_generation=True
    )
    meta: _DraftHomeworkMeta | None = cached_meta
    tried_fast_pg = False
    if not hit:
        if _is_postgresql() and token is not None and parsed_revision is not None:
            tried_fast_pg = True
            cold_rev, meta, found_hw = _pg_try_cold_single_statement_autosave(
                request,
                homework_id,
                question_key_str=question_key,
                revision=parsed_revision,
                token=token,
            )
            if not found_hw or meta is None:
                return JsonResponse({"error": "Homework not found"}, status=404)
            store_tiered_cache_value(
                _DRAFT_HOMEWORK_CACHE,
                cache_key,
                meta,
                generation=generation,
                entry_key=entry_key,
            )
            if cold_rev is not None:
                bump_user_stamp_fast(request.user.pk)
                return JsonResponse({"revision": cold_rev, "saved": True})
        else:
            try:
                meta = _compute_draft_homework_meta(homework_id)
            except _DraftHomeworkNotFound:
                return JsonResponse({"error": "Homework not found"}, status=404)
            store_tiered_cache_value(
                _DRAFT_HOMEWORK_CACHE,
                cache_key,
                meta,
                generation=generation,
                entry_key=entry_key,
            )

    if meta is None:
        return JsonResponse({"error": "Homework not found"}, status=404)
    placement = meta.placement
    course = placement.shared_module.curriculum.course
    module = placement.shared_module
    homework = placement.terminal_homework
    assert homework is not None

    if not tried_fast_pg and _is_postgresql() and token is not None and parsed_revision is not None:
        fast_rev = _pg_try_single_statement_autosave(
            request,
            meta,
            question_key_str=question_key,
            revision=parsed_revision,
            token=token,
        )
        if fast_rev is not None:
            bump_user_stamp_fast(request.user.pk)
            return JsonResponse({"revision": fast_rev, "saved": True})

    live_key = meta.live_key or assignment_key(homework)
    practice_key = meta.practice_key or f"dtc:practice:module:{module.pk}"
    user = request.user
    assert user.pk is not None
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
    if request.POST.get("live_homework_id") and (
        mode != LIVE or not embedded_homework_enabled(course)
    ):
        raise LiveDraftUnavailable
    if mode == LIVE and embedded_homework_enabled(course):
        if _is_postgresql() and not tried_fast_pg and not _live_homework_still_open(homework.pk):
            raise LiveDraftUnavailable
        full = meta.full_questions
        assignment = _live_assignment(placement, homework, full, None, enrollment)
    elif mode == PRACTICE:
        full = []
        assignment = meta.practice_assignment_cached or practice_assignment(
            module, meta.public_questions
        )
    else:
        return JsonResponse({"error": "This homework is not open for answers."}, status=403)
    question = next((item for item in assignment.questions if item.key == question_key), None)
    if question is None:
        return JsonResponse({"error": "Question does not belong to this homework"}, status=404)
    if token is None:
        return JsonResponse({"error": "Draft changed. Reload and try again."}, status=409)
    if parsed_revision is None:
        return JsonResponse({"error": "Invalid revision"}, status=400)
    revision = parsed_revision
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
        # Revisions only increase for a given draft token. Even a lagging
        # reader that has already seen a higher revision proves this save
        # is stale. Missing, older or different-token rows still need the
        # authoritative conditional UPDATE below.
        if draft is not None and draft.token == token and draft.revision > revision:
            return JsonResponse({"error": "Draft changed. Reload and try again."}, status=409)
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
            bump_user_stamp_fast(user.pk)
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
        bump_user_stamp_fast(user.pk)
        return JsonResponse({"revision": updated_revision, "saved": True})

    try:
        with coalesce_orm_draft_stamp_bump():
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
    bump_user_stamp_fast(request.user.pk)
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
    return embedded_questions_context(request, found, rows, bundle=hw_bundle)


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
