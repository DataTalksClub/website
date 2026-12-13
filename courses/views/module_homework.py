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

import uuid
from dataclasses import dataclass, field, replace
from typing import Any

from community_base.homework_steps.models import HomeworkDraft
from community_base.homework_steps.services import (
    DraftConflict,
    find_draft,
    save_answer,
    save_final_fields,
    submit_draft,
    validate_assignment,
)
from community_base.homework_steps.types import Assignment, FinalField, QuestionResult
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from core.shared_public_cache import CONTENT_VALUE_TTL_SECONDS, shared_public_value
from courses.models import CohortSharedModule, Course, Enrollment, SharedLesson, SharedModule
from courses.models.homework import Answer, Homework, Question, Submission
from courses.registration_wall import registration_wall_blocks_user
from courses.services.enrollment_flags import learning_in_public_disabled
from courses.services.learner_state import (
    DraftSnapshot,
    EnrollmentSnapshot,
    SubmissionSnapshot,
)
from courses.services.module_homework import (
    BLOCKED,
    CLOSEST_MATCH_NOTE,
    LIVE,
    PRACTICE,
    PUBLIC,
    SUBMITTED,
    HomeworkSections,
    PublicQuestion,
    ReaderEnrollments,
    answer_mode,
    archive_placement,
    embedded_homework_enabled,
    homework_github_url,
    homework_sections,
    is_closest_match_question,
    module_homework_path,
    module_homework_placement,
    module_homework_step_path,
    next_cohort_start,
    practice_assignment,
    public_questions,
    reader_enrollments,
)
from courses.views.homework_steps import (
    LEARNING_IN_PUBLIC_KEY,
    DtcHomeworkStepsAdapter,
    assignment_key,
    build_state_assignment,
    learning_in_public_cap,
    question_result,
)

#: Modes in which the reader's inputs are live and autosave.
EDITABLE_MODES = frozenset({LIVE, PRACTICE})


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
    def cohort(self):
        return self.placement.cohort

    @property
    def homework(self) -> Homework:
        homework = self.placement.terminal_homework
        assert homework is not None
        return homework

    @property
    def editable(self) -> bool:
        return self.mode in EDITABLE_MODES


def _signed_in_rows(
    questions: list[PublicQuestion],
    answers: dict[str, object],
    *,
    save_url,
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


def _full_questions(homework: Homework) -> list[Question]:
    return list(Question.objects.filter(homework=homework).order_by("id"))


def _live_assignment(
    placement, homework, questions, submission, enrollment, answers=None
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


def _draft_save_url(homework: Homework):
    return lambda key: reverse(
        "embedded_homework_answer",
        kwargs={"homework_id": homework.pk, "question_key": key},
    )


def _seed_values(assignment: Assignment) -> tuple[dict[str, object], dict[str, object]]:
    """The answers and final fields a new draft starts from.

    The same prefill as community-base's ``get_or_seed_draft``: the accepted
    submission's answers, else the assignment's existing ones, limited to the
    assignment's own questions and fields.
    """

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


def draft_for_read(user, assignment: Assignment) -> HomeworkDraft:
    """The learner's draft, or an unsaved one seeded as a new draft would be.

    A GET never writes (intake 8885c3d4): ``get_or_seed_draft`` inserted the
    row on a learner's first view, which sent that INSERT and every later
    statement of the request to the primary.  The unsaved draft carries a
    fresh token at revision 0; the first save that posts both creates the row
    with exactly that token (:func:`draft_for_first_write`).
    """

    found = find_draft(user, assignment)
    if found is not None:
        return found
    answers, fields = _seed_values(assignment)
    # ``user_id`` rather than ``user=``: assigning a related instance asks the
    # router for a write database, which this read must never do.
    unsaved = HomeworkDraft(
        user_id=user.pk, assignment_key=assignment.key, answers=answers, final_fields=fields
    )
    HomeworkDraft.user.field.set_cached_value(unsaved, user)
    return unsaved


def _existing_draft(user, key: str) -> HomeworkDraft | None:
    return HomeworkDraft.objects.filter(user=user, assignment_key=key).first()


def draft_for_first_write(user, assignment: Assignment, token: uuid.UUID) -> HomeworkDraft:
    """The learner's draft for a save, created with the page's ``token`` when none exists.

    ``get_or_create`` on the ``(user, assignment_key)`` unique constraint makes
    the creation happen once: a concurrent save from another tab (another
    token) gets the row the first one created and is refused by the caller's
    token check, exactly as a stale tab is refused once a draft exists.
    """

    found = _existing_draft(user, assignment.key)
    if found is not None:
        return found
    answers, fields = _seed_values(assignment)
    draft, _created = HomeworkDraft.objects.get_or_create(
        user=user,
        assignment_key=assignment.key,
        defaults={"answers": answers, "final_fields": fields, "token": token},
    )
    return draft


def _posted_token(request: HttpRequest) -> uuid.UUID | None:
    try:
        return uuid.UUID(request.POST.get("draft_token", ""))
    except (TypeError, ValueError, AttributeError):
        return None


def _reader_draft(request: HttpRequest, assignment: Assignment) -> HomeworkDraft:
    """A GET reads (and never writes) the draft; a form POST creates it if needed."""

    token = _posted_token(request) if request.method == "POST" else None
    if token is None:
        from courses.services.learner_state import learner_value_active

        if learner_value_active():
            from courses.services.learner_state import learner_drafts

            held = learner_drafts(request.user).get(assignment.key)
            if held is not None:
                return held
        return draft_for_read(request.user, assignment)
    return draft_for_first_write(request.user, assignment, token)


def embedded_homework(
    request: HttpRequest,
    course: Course,
    module: SharedModule,
    *,
    enrich: bool = True,
    enrollments=None,
) -> EmbeddedHomework | None:
    """Resolve the reader's homework for ``module``; ``None`` when there is none.

    ``enrich=False`` skips the rendered instruction sections: a form POST
    redirects without rendering, so it needs the rows but never their
    prompts.  ``enrollments`` reuses the caller's already-loaded reader
    enrollments (the lesson page resolves them for its delivery context), so
    a lesson with anchored questions does not read them twice.
    """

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
    enrollments=None,
) -> EmbeddedHomework | None:
    user = request.user
    if enrollments is None:
        enrollments = reader_enrollments(user, course)
    placement = module_homework_placement(course, module, enrollments)
    if placement is None:
        return None
    homework = placement.terminal_homework
    assert homework is not None
    # The family and the cohort are already in hand: the practice notice and
    # the GitHub link read them through these relations (intake 2a615bbd).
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


def _module_or_404(course_slug: str, module_slug: str) -> tuple[Course, SharedModule]:
    from courses.views.shared_course import _course_or_404, _published_module

    course = _course_or_404(course_slug)
    module = _published_module(course, module_slug)
    if module is None:
        raise Http404(f"No shared module named {module_slug!r}.")
    return course, module


def dispatch_module_homework_step(
    request: HttpRequest, course_slug: str, segment: str, homework_step: str
) -> HttpResponse | None:
    """Answer ``<family>/<segment>/homework/<step>`` when ``segment`` is a shared module.

    The ``cohort_homework`` route registers first and shadows
    ``shared_module_homework_step`` for every slug-shaped step key, so the
    cohort homework view calls in here once it finds no homework of that
    cohort.  A ``SharedModule`` slug never collides with a ``Cohort``
    identifier of the same family, so this is the module's page or nothing.
    Returns ``None`` when no published module owns ``segment``.
    """

    from courses.views.shared_course import _course_or_404, _published_module

    if _published_module(_course_or_404(course_slug), segment) is None:
        return None
    # The registry classifies the page rendered, not the dispatcher.
    request.cache_view_override = "courses.views.module_homework.module_homework_view"  # type: ignore[attr-defined]
    return module_homework_view(
        request, course_slug=course_slug, module_slug=segment, homework_step=homework_step
    )


def _answered_on_cohort_page(course: Course, found: EmbeddedHomework) -> bool:
    """A running cohort's open homework on a course that answers on the cohort page.

    Without ``Course.embedded_homework`` the learner submits on their cohort's
    homework page; here the same homework is only ever content or practice.
    """

    return not embedded_homework_enabled(course) and found.mode in {LIVE, BLOCKED}


def _practice_context(found: EmbeddedHomework) -> dict[str, object]:
    if found.mode != PRACTICE:
        return {}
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
    return {
        "next_cohort_start": start,
        "archive_cohort": archive.cohort if archive else None,
        "archive_homework": archive.terminal_homework if archive else None,
    }


def embedded_questions_context(found: EmbeddedHomework, rows=None) -> dict[str, object]:
    """The template context of the shared questions partial."""

    return {
        "embedded": found,
        "embedded_rows": found.rows if rows is None else rows,
        "embedded_mode": found.mode,
        "embedded_editable": found.editable,
        "embedded_draft": found.draft,
        "embedded_answered": sum(
            1 for row in (found.rows if rows is None else rows) if row.value or row.selected
        ),
        "embedded_homework_url": module_homework_path(found.course, found.module),
        **_practice_context(found),
    }


def _build_steps(found: EmbeddedHomework) -> list[HomeworkStep]:
    """Ordered subparts for a module homework: intro (when present), each question, review."""

    steps: list[HomeworkStep] = []
    if found.sections.intro_html.strip():
        steps.append(
            HomeworkStep(
                key="intro",
                title="Introduction",
                url=module_homework_step_path(found.course, found.module, "intro"),
                kind="intro",
            )
        )
    for row in found.rows:
        done = found.mode not in {PUBLIC, BLOCKED} and bool(row.value or row.selected)
        steps.append(
            HomeworkStep(
                key=row.question.key,
                title=row.prompt_label or f"Question {row.question.number}",
                url=module_homework_step_path(found.course, found.module, row.question.key),
                kind="question",
                done=done,
                row=row,
            )
        )
    steps.append(
        HomeworkStep(
            key="review",
            title="Review & submit" if found.mode == LIVE else "Review",
            url=module_homework_step_path(found.course, found.module, "review"),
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


def _review_rows(found: EmbeddedHomework) -> list[dict[str, object]]:
    return [
        {
            "key": row.question.key,
            "title": row.prompt_label or f"Question {row.question.number}",
            "url": module_homework_step_path(found.course, found.module, row.question.key),
            "answer": _row_answer_display(row),
            "answered": bool(row.value or row.selected),
            "result": row.result,
        }
        for row in found.rows
    ]


def module_homework_view(
    request: HttpRequest,
    course_slug: str,
    module_slug: str,
    homework_step: str | None = None,
) -> HttpResponse:
    course, module = _module_or_404(course_slug, module_slug)
    if request.user.is_authenticated:
        request.private_response_required = True  # type: ignore[attr-defined]
    # A form POST redirects without rendering: it needs the rows but never
    # their rendered instruction sections.
    found = embedded_homework(request, course, module, enrich=request.method != "POST")
    if found is None:
        raise Http404("This module sets no homework.")
    if _answered_on_cohort_page(course, found):
        return redirect(
            "cohort_homework", course.slug, found.cohort.identifier, found.homework.slug
        )
    if request.method == "POST":
        return _submit(request, found)

    steps = _build_steps(found)
    step_keys = {step.key for step in steps}
    if homework_step is not None:
        if homework_step not in step_keys:
            return redirect(
                module_homework_step_path(course, module, _default_step_key(found, steps))
            )
        active_key = homework_step
    else:
        active_key = _default_step_key(found, steps)

    resolved_steps = [replace(step, current=(step.key == active_key)) for step in steps]
    active_index = next(i for i, step in enumerate(resolved_steps) if step.current)
    active_step = resolved_steps[active_index]
    previous_step = resolved_steps[active_index - 1] if active_index > 0 else None
    next_step = resolved_steps[active_index + 1] if active_index + 1 < len(resolved_steps) else None

    from courses.course_state import homework_is_live
    from courses.services.course_rail import course_rail, lessons_of

    lessons = lessons_of(module)
    canonical_path = module_homework_path(course, module)
    canonical_url = f"https://datatalks.club{canonical_path}"
    request._resolved_canonical_url = canonical_url  # type: ignore[attr-defined]
    homework = found.homework
    previous_lesson = lessons[-1] if lessons else None
    # The self-paced page (no cohort running, the homework not open): the
    # rail row is content only.
    self_paced = not homework_is_live(found.cohort, homework)
    submission_recorded_message = ""
    if found.mode == LIVE and found.submission is not None:
        saved_at = found.submission.submitted_at
        if saved_at is not None:
            from django.utils import timezone as dj_timezone

            stamp = dj_timezone.localtime(saved_at).strftime("%b %-d, %Y, %H:%M %Z")
            submission_recorded_message = (
                f"Last saved {stamp}. You can update your answers until the deadline."
            )
        else:
            submission_recorded_message = (
                "Your submitted answers are loaded below. You can update them until the deadline."
            )
    return render(
        request,
        "courses/module_homework.html",
        {
            "course_family": course,
            "module": module,
            "lessons": lessons,
            "rail": course_rail(request.user, module),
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
            "review_rows": _review_rows(found),
            # The rail draws the learner's status only beside a row that is
            # not the current page; here the rail's row is this homework, so
            # its status is never drawn and costs no state computation.
            "rail_homework_state": None,
            "rail_self_paced": self_paced,
            "homework": homework,
            "homework_github_url": homework_github_url(homework),
            "submission_recorded_message": submission_recorded_message,
            "module_url": f"/courses/{course.slug}/{module.slug}",
            "previous_lesson": previous_lesson,
            # The shared reading row (`core/_reading_nav.html`) takes plain
            # strings: an `{% include %}` argument cannot traverse a missing
            # neighbor the way `{{ }}` can, so the title travels beside the
            # lesson object, empty when there is no previous lesson.
            "previous_lesson_title": previous_lesson.title if previous_lesson else "",
            "previous_lesson_url": (
                f"/courses/{course.slug}/{module.slug}/{previous_lesson.slug}"
                if previous_lesson
                else ""
            ),
            "cohort_homework_url": (
                # A live cohort's homework URL redirects back to this module
                # page, so the "Full results" link must use the classic-view
                # escape hatch or it loops onto itself.
                f"/courses/{course.slug}/{found.cohort.identifier}/homework/{homework.slug}"
                + "?homework_view=classic"
            ),
            "canonical_url": canonical_url,
            "final_fields": found.final_fields,
            "learning_in_public": found.learning_in_public,
            "submission": found.submission,
            **embedded_questions_context(found),
        },
    )


def _posted_answer(request: HttpRequest, row: QuestionRow):
    name = f"answer-{row.question.key}"
    if row.question.kind == "checkbox":
        return [value for value in request.POST.getlist(name) if value]
    return request.POST.get(name, "")


def _return_path(request: HttpRequest, fallback: str) -> str:
    target = request.POST.get("next", "")
    if target and url_has_allowed_host_and_scheme(
        target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return target
    return fallback


def _save_posted(request: HttpRequest, found: EmbeddedHomework, draft: HomeworkDraft):
    """Save every answer the form posted (a ``present-<key>`` marker) into the draft.

    A form that draws only some questions (a lesson's anchored ones) leaves the
    others alone; an unanswered radio or checkbox group posts nothing but its
    marker, which clears that answer.
    """

    assert found.assignment is not None
    for row in found.rows:
        if f"present-{row.question.key}" not in request.POST:
            continue
        draft = save_answer(
            request.user,
            found.assignment,
            question_key=row.question.key,
            answer=_posted_answer(request, row),
            revision=draft.revision,
            token=draft.token,
            draft=draft,
        )
        # ``save_answer`` persists with a revision-guarded queryset ``update()``
        # (no ``post_save``): bump the learner explicitly.
        from courses.services.learner_state import bump_learner_for_user

        bump_learner_for_user(request.user)
    if found.mode == LIVE and found.learning_in_public is not None:
        if LEARNING_IN_PUBLIC_KEY in request.POST:
            draft = save_answer(
                request.user,
                found.assignment,
                question_key=LEARNING_IN_PUBLIC_KEY,
                answer=request.POST.get(LEARNING_IN_PUBLIC_KEY, ""),
                revision=draft.revision,
                token=draft.token,
                draft=draft,
            )
            # Revision-guarded ``update()``, no signal: bump explicitly.
            from courses.services.learner_state import bump_learner_for_user

            bump_learner_for_user(request.user)
    final_fields: tuple[FinalField, ...] = found.assignment.final_fields
    if (
        found.mode == LIVE
        and final_fields
        and all(item.key in request.POST for item in final_fields)
    ):
        draft = save_final_fields(
            request.user,
            found.assignment,
            values={item.key: request.POST.get(item.key, "").strip() for item in final_fields},
            revision=draft.revision,
            token=draft.token,
            draft=draft,
        )
        from courses.services.learner_state import bump_learner_for_user

        bump_learner_for_user(request.user)
    return draft


def _changed_elsewhere(request: HttpRequest, destination: str) -> HttpResponse:
    messages.error(
        request,
        "Your answers changed in another tab. Check them and save again.",
        extra_tags="homework",
    )
    return redirect(destination)


def _submit(
    request: HttpRequest,
    found: EmbeddedHomework,
) -> HttpResponse:
    """Save the posted answers; with ``intent=submit``, then submit the draft once."""

    page = module_homework_path(found.course, found.module)
    next_step = request.POST.get("next_step", "").strip()
    intent = request.POST.get("intent", "save" if next_step else "submit")
    if found.mode == BLOCKED:
        raise PermissionDenied("Registration approval is required before submitting.")
    if found.mode not in EDITABLE_MODES or found.draft is None or found.assignment is None:
        messages.error(request, "This homework is not open for submissions.", extra_tags="homework")
        return redirect(page)
    if intent == "submit" and found.mode != LIVE:
        messages.error(
            request, "Practice answers are saved, never submitted.", extra_tags="homework"
        )
        return redirect(page)
    if request.POST.get("draft_token", "") != str(found.draft.token):
        return _changed_elsewhere(request, page)
    try:
        draft = _save_posted(request, found, found.draft)
        if intent != "submit":
            # The step forms post their own step as ``next_step``; only the
            # rows in hand can name a valid one (the rail steps are a render
            # concern and are never built on a POST).
            valid_keys = {"intro", "review"} | {row.question.key for row in found.rows}
            if next_step and next_step in valid_keys:
                return redirect(module_homework_step_path(found.course, found.module, next_step))
            messages.success(request, "Your answers are saved.", extra_tags="homework")
            return redirect(_return_path(request, page))
        adapter = DtcHomeworkStepsAdapter(
            found.cohort, found.homework, found.full_questions or _full_questions(found.homework)
        )
        result = submit_draft(
            request, found.assignment, adapter, revision=draft.revision, token=draft.token
        )
    except DraftConflict:
        return _changed_elsewhere(request, page)
    except ValidationError as error:
        for message in error.messages:
            messages.error(request, message, extra_tags="homework")
        return redirect(page)
    if isinstance(result, HttpResponse) and result.status_code not in (301, 302, 303):
        return result
    return redirect(page)


@require_POST
def save_embedded_answer(request: HttpRequest, homework_id: int, question_key: str):
    """Autosave exactly one answer at the caller's draft revision (AISL's endpoint)."""

    if not request.user.is_authenticated:
        return JsonResponse({"error": "Authentication required"}, status=401)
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
    if placement is None:
        return JsonResponse({"error": "Homework not found"}, status=404)
    course = placement.shared_module.curriculum.course
    module = placement.shared_module
    homework = placement.terminal_homework
    assert homework is not None
    enrollments: ReaderEnrollments = reader_enrollments(request.user, course)
    submission = Submission.objects.filter(homework=homework, student=request.user).first()
    mode = answer_mode(
        request.user,
        placement.cohort,
        homework,
        enrollments,
        submission=submission,
        wall_blocked=registration_wall_blocks_user(placement.cohort, request.user),
    )
    if mode == LIVE and embedded_homework_enabled(course):
        enrollment = enrollments.by_cohort.get(placement.cohort_id)
        full = _full_questions(homework)
        # Seeding a brand-new draft copies the submission's answers; a save
        # onto an existing draft never reads them, so steady-state autosaves
        # skip that query.  The probe doubles as the draft lookup below.
        existing = _existing_draft(request.user, assignment_key(homework))
        submission_answers = (
            list(Answer.objects.filter(submission=submission))
            if existing is None and submission is not None
            else []
        )
        assignment = _live_assignment(
            placement, homework, full, submission, enrollment, answers=submission_answers
        )
    elif mode == PRACTICE:
        existing = None
        assignment = practice_assignment(module, public_questions(homework))
    else:
        return JsonResponse({"error": "This homework is not open for answers."}, status=403)
    question = next((item for item in assignment.questions if item.key == question_key), None)
    if question is None:
        return JsonResponse({"error": "Question does not belong to this homework"}, status=404)
    token = _posted_token(request)
    if token is None:
        return JsonResponse({"error": "Draft changed. Reload and try again."}, status=409)
    try:
        revision = int(request.POST.get("revision", ""))
        if revision < 0:
            raise ValueError
    except ValueError:
        return JsonResponse({"error": "Invalid revision"}, status=400)
    # The page drew an unsaved draft when the learner had none; its first
    # save (revision 0) creates the row with the page's token.
    if existing is not None:
        draft = existing
    elif revision == 0:
        draft = draft_for_first_write(request.user, assignment, token)
    else:
        draft = _existing_draft(request.user, assignment.key)
    if draft is None or draft.token != token:
        return JsonResponse({"error": "Draft changed. Reload and try again."}, status=409)
    answer = (
        request.POST.getlist("answer")
        if question.type == "checkbox"
        else request.POST.get("answer", "")
    )
    try:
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
    from courses.services.learner_state import bump_learner_for_user

    # ``save_answer`` persists with a revision-guarded queryset ``update()``
    # (no ``post_save``): bump the learner explicitly.
    bump_learner_for_user(request.user)
    return JsonResponse({"revision": draft.revision, "saved": True})


def lesson_embedded(
    request: HttpRequest,
    course: Course,
    module: SharedModule,
    lesson: SharedLesson,
    homework: Homework | None = None,
    *,
    enrollments=None,
) -> EmbeddedHomework | None:
    """The anchored-question homework of one lesson page, or ``None``.

    Only the questions of the reader's homework that the course repository
    anchored to this lesson, and never a running cohort's open homework on a
    course that answers on the cohort page.  ``enrollments`` reuses the
    caller's already-loaded reader enrollments (the lesson page resolves them
    for its delivery context), so a lesson with anchored questions does not
    read them twice.  The caller reuses the returned rows for the rail's
    homework state instead of reading the submission and draft a second time.
    """

    # A cheap check first (the cached public questions of the homework the
    # page already resolved for its rail, else the reader's placement), so a
    # lesson with no anchored question never seeds a draft or reads the
    # reader's enrollments and submission.
    if homework is None:
        if enrollments is None:
            enrollments = reader_enrollments(request.user, course)
        placement = module_homework_placement(course, module, enrollments)
        homework = placement.terminal_homework if placement is not None else None
    if homework is None:
        return None
    if not any(question.lesson_id == lesson.pk for question in public_questions(homework)):
        return None
    found = embedded_homework(request, course, module, enrollments=enrollments)
    if found is None or _answered_on_cohort_page(course, found):
        return None
    return found


def lesson_embedded_questions(
    request: HttpRequest,
    course: Course,
    module: SharedModule,
    lesson: SharedLesson,
    homework: Homework | None = None,
    *,
    enrollments=None,
) -> dict[str, object]:
    """The anchored-question block of one lesson page, or nothing.

    Only the questions of the reader's homework that the course repository
    anchored to this lesson, and never a running cohort's open homework on a
    course that answers on the cohort page.  ``enrollments`` reuses the
    caller's already-loaded reader enrollments (the lesson page resolves them
    for its delivery context), so a lesson with anchored questions does not
    read them twice.
    """

    found = lesson_embedded(request, course, module, lesson, homework, enrollments=enrollments)
    if found is None:
        return {}
    rows = [row for row in found.rows if row.question.lesson_id == lesson.pk]
    if not rows:
        return {}
    return embedded_questions_context(found, rows)


__all__ = (
    "PUBLIC",
    "embedded_homework",
    "embedded_questions_context",
    "lesson_embedded",
    "lesson_embedded_questions",
    "module_homework_view",
    "save_embedded_answer",
)
