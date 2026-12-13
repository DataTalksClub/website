from dataclasses import dataclass, field
from pathlib import PurePosixPath

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ObjectDoesNotExist
from django.db import connection
from django.shortcuts import get_object_or_404
from django.utils import timezone

from core.ttl_cache import SharedTTLCache
from courses.models.cohort import Cohort, Enrollment, User
from courses.models.homework import (
    Answer,
    AnswerTypes,
    Homework,
    Question,
    Submission,
)
from courses.models.homework_solution import HomeworkSolution
from courses.models.shared_curriculum import CohortSharedModule, SharedLesson
from courses.registration_wall import registration_wall_context
from courses.services.course_rail import (
    NAVIGATION_LESSON_DEFERRED_FIELDS,
    RAIL_MODULE_DEFERRED_FIELDS,
)
from courses.services.deadline_availability import homework_accepting_submissions
from courses.services.enrollment import enroll_learner
from courses.services.enrollment_flags import learning_in_public_disabled
from courses.services.registration_campaigns import active_campaign_for_cohort
from courses.views.homework_answers import ANY_ANSWER_NOTE, process_question_options
from courses.views.url_utils import cohort_url


@dataclass(frozen=True)
class HomeworkDetailContextData:
    course: Cohort
    homework: Homework
    questions: list[Question]
    submission: Submission | None
    enrollment: Enrollment | None


@dataclass(frozen=True)
class HomeworkDetailObjects:
    course: Cohort
    homework: Homework
    questions: list[Question]
    #: The shared-curriculum placement this homework closes (``None`` for a
    #: flat/legacy cohort). Read once inside the objects cache below so every
    #: homework GET reuses it instead of querying the placement table per
    #: request.
    placement: CohortSharedModule | None = None
    #: The placement module's published lessons and the homework solution's
    #: ``(published, publish_at)``. Viewer-independent like the rest, so they
    #: ride in the same entry: one shared round trip per GET, and the lesson
    #: bodies the rail never draws stay deferred.
    shared_lessons: list[SharedLesson] = field(default_factory=list)
    solution_publication: tuple[bool, object] | None = None


@dataclass(frozen=True)
class AuthenticatedHomeworkContext:
    context: dict
    submission: Submission | None
    enrollment: Enrollment
    #: The submission's answers, read once and shared by the page render and
    #: the learner state (``None`` when there is no submission to read).
    answers: list[Answer] | None = None


def homework_deadline_passed(homework: Homework) -> bool:
    return homework.due_date < timezone.now()


def homework_state_context(homework: Homework) -> dict[str, bool]:
    accepting_submissions = homework_accepting_submissions(homework)
    return {
        "disabled": not accepting_submissions,
        "accepting_submissions": accepting_submissions,
        "deadline_passed": homework_deadline_passed(homework),
    }


def homework_instructions_url(
    course: Cohort,
    homework: Homework,
) -> str:
    """Return the explicit or source-backed instructions URL for a homework."""

    if homework.instructions_url:
        return homework.instructions_url

    repository_url = course.course.github_repo_url or course.github_repo_url
    if not repository_url or not homework.source_path or not homework.source_commit_sha:
        return ""

    instructions_path = PurePosixPath(homework.source_path).with_suffix(".md")
    return (
        f"{repository_url.rstrip('/')}/blob/"
        f"{homework.source_commit_sha}/{instructions_path.as_posix()}"
    )


def homework_terminal_module(homework: Homework):
    """Return the legacy module this homework closes, or None otherwise.

    ``Module.terminal_homework`` is a one-to-one, so the reverse accessor
    raises rather than returning ``None`` for a cohort that publishes no
    ``Module`` at all -- which is every cohort except a
    ``curriculum_format=modules`` one; a flat/legacy cohort and a
    ``curriculum_format=shared`` cohort both land here. The page uses this
    for the module crumb and the back-to-module link, both of which must
    simply disappear there in favour of the shared-curriculum equivalent
    (see :func:`homework_shared_module_placement`).
    """

    try:
        return homework.terminal_module
    except ObjectDoesNotExist:
        return None


def homework_shared_module_placement(
    homework: Homework, *, defer_module_body: bool = False
) -> CohortSharedModule | None:
    """Return the shared-curriculum module placement this homework closes.

    A ``curriculum_format=shared`` cohort never creates a legacy ``Module``
    row (see :func:`homework_terminal_module`), so its module context lives
    instead on the ``CohortSharedModule`` placement that names this homework
    as the module's terminal homework. A homework can be the terminal
    homework of at most one placement, since a placement's terminal homework
    must belong to the placement's own cohort and a homework belongs to one
    cohort.

    ``defer_module_body`` leaves the shared module's wide overview columns
    out of the row: the homework page only draws the module's slug, title
    and number, so a cached placement neither transfers nor unpickles them
    on every read.
    """

    placements = CohortSharedModule.objects.filter(terminal_homework=homework).select_related(
        "shared_module",
        "shared_module__curriculum",
        "shared_module__curriculum__course",
    )
    if defer_module_body:
        placements = placements.defer(
            *(f"shared_module__{field}" for field in RAIL_MODULE_DEFERRED_FIELDS)
        )
    return placements.first()


#: A homework page's viewer-independent reads (the cohort, the homework, its
#: questions and the module it closes) live in the shared cache (Redis in
#: production), so a learner stepping through questions does not pay six
#: round trips to the primary per request for rows that change only on a
#: content sync.  Any write to these models replaces the generation for every
#: worker at once; the TTL only bounds writes that send no ``post_save``.
_HOMEWORK_PAGE_TTL_SECONDS = 300.0

_HOMEWORK_OBJECTS_CACHE: SharedTTLCache[
    tuple[str, str, str, tuple[str, ...]], "HomeworkDetailObjects"
] = SharedTTLCache(
    "courses.homework_page_objects",
    ttl_seconds=_HOMEWORK_PAGE_TTL_SECONDS,
    invalidated_by_labels=frozenset(
        {
            "courses.course",
            "courses.cohort",
            "courses.homework",
            "courses.homeworksolution",
            "courses.question",
            "courses.module",
            # The placement, its lessons and the solution publication ride in
            # this entry (see ``homework_detail_objects``).
            "courses.cohortsharedmodule",
            "courses.sharedmodule",
            "courses.sharedcurriculum",
            "courses.sharedlesson",
        }
    ),
)


def _savepoint_scope() -> tuple[str, ...]:
    # Inside a test transaction a cached row must not outlive its savepoint.
    savepoints = getattr(connection, "savepoint_ids", None)
    return tuple(savepoints) if savepoints else ()


def _solution_published(publication: tuple[bool, object] | None) -> bool:
    # Mirrors ``HomeworkSolution.objects.published()``.
    if publication is None:
        return False
    published, publish_at = publication
    return bool(published) or (publish_at is not None and publish_at <= timezone.now())


def homework_navigation_context(
    course: Cohort,
    homework: Homework,
    detail: HomeworkDetailObjects | None = None,
) -> dict[str, object]:
    """Provide the module/breadcrumb context this homework is reached through.

    ``detail`` is the cached page objects the view already holds; without it
    the entry is read here (one shared round trip, usually a hit).
    """

    if detail is None:
        detail = homework_detail_objects(course.course.slug, homework.slug, course.identifier)
    shared_placement = detail.placement
    shared_homework_module = shared_placement.shared_module if shared_placement else None
    shared_homework_module_lessons = detail.shared_lessons
    return {
        "solution_url": (
            cohort_url(course, "cohort_homework_solution", homework_slug=homework.slug)
            if _solution_published(detail.solution_publication)
            else ""
        ),
        "instructions_url": homework_instructions_url(course, homework),
        "homework_module": homework_terminal_module(homework),
        "shared_homework_module": shared_homework_module,
        "shared_homework_module_lessons": shared_homework_module_lessons,
        # A closed shared-curriculum cohort is a legacy workspace: the
        # current edition's lesson rail is not its own, and the page keeps
        # the classic one-page form (Cohort.legacy_workspace).
        "legacy_workspace": course.legacy_workspace,
    }


def homework_detail_build_context_not_authenticated(
    course: Cohort,
    homework: Homework,
    questions: list[Question],
    detail: HomeworkDetailObjects | None = None,
) -> dict:
    # Correct answers are login-only on every homework page: a signed-out
    # visitor (and every cached public copy) sees the questions and their
    # options, never which option is right or the expected free-form answer.
    question_answers = public_question_answers(questions, scored=homework.is_scored())
    accepting_submissions = homework_accepting_submissions(homework)
    context = {
        "course": course,
        "course_family": course.course,
        "homework": homework,
        "question_answers": question_answers,
        "is_authenticated": False,
        "homework_state": None,
        "disabled": True,
        "accepting_submissions": accepting_submissions,
        "deadline_passed": homework_deadline_passed(homework),
    }
    context.update(homework_navigation_context(course, homework, detail))
    context.update(registration_wall_context(course, AnonymousUser()))
    context["registration_campaign"] = active_campaign_for_cohort(course)

    return context


def public_question_answers(
    questions: list[Question], *, scored: bool = False
) -> list[tuple[Question, dict]]:
    """Each question with its options and no answer key, for a signed-out page.

    A scored free-form question that accepts any answer still says so: that
    note is not an answer key.
    """

    question_answers = []
    for question in questions:
        if question.has_choice_answers():
            processed: dict = {
                "options": [
                    {"value": option, "is_selected": False, "index": index}
                    for index, option in enumerate(question.get_possible_answers(), start=1)
                ]
            }
        else:
            processed = {"text": ""}
            if scored and question.answer_type == AnswerTypes.ANY.value:
                processed["expected_note"] = ANY_ANSWER_NOTE
        question_answers.append((question, processed))
    return question_answers


def submission_answer_map(
    submission: Submission | None,
    answers: list[Answer] | None = None,
) -> dict[int, Answer]:
    if not submission:
        return {}

    if answers is None:
        answers = list(Answer.objects.filter(submission=submission).select_related("question"))
    answer_map = {}
    for answer in answers:
        answer_map[answer.question_id] = answer
    return answer_map


def question_answers_for_submission(
    homework: Homework,
    questions: list[Question],
    submission: Submission | None,
    *,
    answers: list[Answer] | None = None,
) -> list[tuple[Question, dict]]:
    question_answers_map = submission_answer_map(submission, answers=answers)
    question_answers = []

    for question in questions:
        answer = question_answers_map.get(question.id)
        processed_answer = process_question_options(
            homework,
            question,
            answer,
        )
        question_answer = (question, processed_answer)
        question_answers.append(question_answer)

    return question_answers


def homework_detail_build_context_authenticated(
    data,
    *,
    answers: list[Answer] | None = None,
    detail: HomeworkDetailObjects | None = None,
) -> dict:
    question_answers = question_answers_for_submission(
        data.homework,
        data.questions,
        data.submission,
        answers=answers,
    )
    disable_learning_in_public = learning_in_public_disabled(data.enrollment)
    state_context = homework_state_context(data.homework)
    context = {
        "course": data.course,
        "course_family": data.course.course,
        "homework": data.homework,
        "question_answers": question_answers,
        "submission": data.submission,
        "is_authenticated": True,
        # Filled by the classic GET view; the stepper carries its own.
        "homework_state": None,
        "disable_learning_in_public": disable_learning_in_public,
    }
    context.update(state_context)
    context.update(homework_navigation_context(data.course, data.homework, detail))
    return context


def homework_detail_objects(
    course_slug: str,
    homework_slug: str,
    cohort_identifier: str | int | None = None,
):
    def compute() -> HomeworkDetailObjects:
        lookup: dict[str, object] = {"slug": homework_slug}
        if cohort_identifier is None:
            lookup["course__slug"] = course_slug
        else:
            lookup["course__course__slug"] = course_slug
            lookup["course__identifier"] = str(cohort_identifier)
        homework = get_object_or_404(
            Homework.objects.select_related("course__course", "terminal_module"),
            **lookup,
        )
        course = homework.course
        questions = list(Question.objects.filter(homework=homework).order_by("id"))
        # Everything else the page draws from these rows rides in the same
        # entry: the placement this homework closes (so the embedded-homework
        # redirect, the navigation rows and the module rail reuse it instead
        # of querying ``courses_cohortsharedmodule`` per request), the
        # placement module's published lessons and the solution's publication.
        # One shared round trip per GET; a 404 raises out of ``compute`` and
        # is never cached, so module-step fallthrough URLs pay nothing extra.
        placement = homework_shared_module_placement(homework, defer_module_body=True)
        shared_module = placement.shared_module if placement is not None else None
        shared_lessons = (
            list(
                SharedLesson.objects.filter(module=shared_module, published=True)
                .defer(*NAVIGATION_LESSON_DEFERRED_FIELDS)
                .order_by("position", "id")
            )
            if shared_module is not None
            else []
        )
        solution = (
            HomeworkSolution.objects.filter(homework=homework)
            .values_list("published", "publish_at")
            .first()
        )
        return HomeworkDetailObjects(
            course=course,
            homework=homework,
            questions=questions,
            placement=placement,
            shared_lessons=shared_lessons,
            solution_publication=tuple(solution) if solution is not None else None,
        )

    # A 404 raises out of ``compute`` and is never cached.
    return _HOMEWORK_OBJECTS_CACHE.get_or_compute(
        (
            course_slug,
            "" if cohort_identifier is None else str(cohort_identifier),
            homework_slug,
            _savepoint_scope(),
        ),
        compute,
    )


def authenticated_homework_context(
    user: User,
    course: Cohort,
    homework: Homework,
    questions: list[Question],
    *,
    create_enrollment: bool = False,
    submission: Submission | None = None,
    submission_loaded: bool = False,
    answers: list[Answer] | None = None,
    detail: HomeworkDetailObjects | None = None,
):
    from courses.services.learner_state import learner_value_active

    use_value = learner_value_active() and not create_enrollment
    if not submission_loaded:
        if use_value:
            from courses.services.learner_state import learner_submissions

            submission = learner_submissions(user).get(homework.pk)
        else:
            submission = Submission.objects.filter(
                homework=homework,
                student=user,
            ).first()
    if create_enrollment:
        # Only the authorized mutation path (an actual POST submission) may
        # create the enrollment it submits against.  A GET/HEAD render, a
        # copied URL, or a context preference never enrolls the reader.
        enrollment, _ = enroll_learner(user, course)
    elif use_value:
        from courses.services.learner_state import learner_enrollments

        enrollment = next(
            (row for row in learner_enrollments(user) if row.course_id == course.pk),
            None,
        )
    else:
        hit, enrollment = _request_enrollment(user, course)
        if not hit:
            enrollment = Enrollment.objects.filter(
                student=user,
                course=course,
            ).first()
    if answers is None and submission is not None:
        if use_value:
            from courses.services.learner_state import learner_answers

            answers = list(learner_answers(user).get(submission.pk, ()))
        else:
            # One read shared by the page render and the learner state below;
            # the questions are already in hand, so no select_related is needed.
            answers = list(Answer.objects.filter(submission=submission))
    context_data = HomeworkDetailContextData(
        course=course,
        homework=homework,
        questions=questions,
        submission=submission,
        enrollment=enrollment,
    )
    context = homework_detail_build_context_authenticated(
        context_data,
        answers=answers,
        detail=detail,
    )
    context.update(registration_wall_context(course, user))
    context["registration_campaign"] = active_campaign_for_cohort(course)
    if context["registration_wall_blocked"]:
        context["disabled"] = True
    return AuthenticatedHomeworkContext(
        context=context,
        submission=submission,
        enrollment=enrollment,
        answers=answers,
    )


def _request_enrollment(user: User, course: Cohort) -> tuple[bool, Enrollment | None]:
    """The reader's enrollment for ``course`` when this request already read it.

    The view calls ``practice_notice`` before this context, which reads the
    viewer's enrollments through ``viewer_state.viewer_enrollments`` (memoized
    per request) whenever the family runs a self-paced edition.  Reading the
    same row again here would query ``courses_enrollment`` twice per GET, so
    reuse the memoized rows when they are already in hand: the snapshot holds
    every enrollment of the reader, so a warmed memo answers "none" too, with
    no query at all.  Only a warmed memo is consulted (``False``): filling it
    here would read every enrollment of the reader for families that never
    needed them.  A GET never enrolls, so the snapshot cannot go stale
    mid-request.
    """

    from core.request_cache import current_memo

    memo = current_memo()
    if memo is None or not getattr(user, "is_authenticated", False):
        return False, None
    key = f"courses.viewer_enrollments:{user.pk}"
    if key not in memo:
        return False, None
    return True, next((row for row in memo[key] if row.course_id == course.pk), None)
