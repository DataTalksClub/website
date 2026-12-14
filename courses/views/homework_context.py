from collections.abc import Callable, Hashable, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any
from uuid import UUID

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ObjectDoesNotExist
from django.db import connection, transaction
from django.db.models import Exists, OuterRef, Q, Subquery
from django.db.models.functions import JSONObject
from django.http import HttpRequest
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from core import ttl_cache
from core.ttl_cache import MonotonicTTLCache, SharedTTLCache, TieredTTLCache
from course_management.mail_payloads import normalized_user_email
from courses.models.cohort import (
    Cohort,
    CourseRegistration,
    DeliveryMode,
    Enrollment,
    RegistrationCampaign,
    User,
)
from courses.models.homework import (
    Answer,
    AnswerTypes,
    Homework,
    Question,
    Submission,
)
from courses.models.homework_solution import HomeworkSolution
from courses.models.project import Project, ProjectState
from courses.models.shared_curriculum import (
    CohortSharedModule,
    SharedLesson,
    SharedLessonReadState,
    SharedModule,
)
from courses.registration_wall import registration_wall_context
from courses.services.attempt_flow import LearnerAttempts, learner_attempts
from courses.services.course_rail import (
    NAVIGATION_LESSON_DEFERRED_FIELDS,
    RAIL_MODULE_DEFERRED_FIELDS,
    CourseRail,
    RailModule,
)
from courses.services.deadline_availability import homework_accepting_submissions
from courses.services.enrollment import enroll_learner
from courses.services.enrollment_flags import learning_in_public_disabled
from courses.services.module_numbering import module_number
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
    #: Viewer-independent campaign, rail outline modules, module-placed projects,
    #: self-paced family flag, and precomputed paths/public questions so neither
    #: anonymous misses nor signed-in GETs touch ``anonymous_pages`` manifests
    #: or repeat ``reverse()`` / option formatting per request.
    registration_campaign: RegistrationCampaign | None = None
    rail_modules: tuple[SharedModule, ...] = ()
    module_projects: tuple[Project, ...] = ()
    family_runs_self_paced: bool = False
    instructions_url: str = ""
    solution_url_path: str = ""
    canonical_homework_url: str = ""
    terminal_module: Any = None
    public_answers: tuple[tuple[Question, dict[str, Any]], ...] = ()


@dataclass(frozen=True)
class AuthenticatedHomeworkContext:
    context: dict
    submission: Submission | None
    enrollment: Enrollment | None
    #: The submission's answers, read once and shared by the page render and
    #: the learner state (``None`` when there is no submission to read).
    answers: list[Answer] | None = None


@dataclass(frozen=True)
class CohortHomeworkViewerState:
    """Page-scoped learner rows for a cold/post-submit cohort homework GET.

    Loaded in one query when ``LearnerState`` missed in ``batch_homework_default_reads``
    so a post-submit redirect never rebuilds the full 8-query ``LearnerState``
    (all registrations, invite/Slack, all submissions, projects, units).
    """

    enrollment: Any
    submission: Any
    answers: list[Any] | None
    draft: Any
    wall_context: dict[str, Any]
    is_self_paced_practice: bool
    read_lessons: dict[int, int]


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
    """Return the legacy module this homework closes, or None otherwise."""

    try:
        return homework.terminal_module
    except ObjectDoesNotExist:
        return None


def homework_shared_module_placement(
    homework: Homework, *, defer_module_body: bool = False
) -> CohortSharedModule | None:
    """Return the shared-curriculum module placement this homework closes."""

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
#: questions, the module it closes, its active campaign, and its rail outline)
#: live in the shared cache (Redis in production), so a learner or an anonymous
#: miss renders with one batched ``default.get_many`` round trip.
_HOMEWORK_PAGE_TTL_SECONDS = 300.0

_HOMEWORK_OBJECTS_INVALIDATED_BY = frozenset(
    {
        "courses.course",
        "courses.cohort",
        "courses.homework",
        "courses.homeworksolution",
        "courses.question",
        "courses.module",
        "courses.registrationcampaign",
        "courses.cohortsharedmodule",
        "courses.sharedmodule",
        "courses.sharedcurriculum",
        "courses.sharedlesson",
        "courses.project",
        "cb_coursework.reviewcriteriaset",
    }
)

_HOMEWORK_OBJECTS_CACHE: SharedTTLCache[
    tuple[str, str, str, tuple[str, ...]], "HomeworkDetailObjects"
] = SharedTTLCache(
    "courses.homework_page_objects",
    ttl_seconds=_HOMEWORK_PAGE_TTL_SECONDS,
    invalidated_by_labels=_HOMEWORK_OBJECTS_INVALIDATED_BY,
)

_HOMEWORK_POST_LOCAL_CACHE: MonotonicTTLCache[
    tuple[str, str, str, tuple[str, ...]], "HomeworkDetailObjects"
] = MonotonicTTLCache(
    ttl_seconds=5.0,
    invalidated_by_labels=_HOMEWORK_OBJECTS_INVALIDATED_BY,
)

_COHORT_HOMEWORK_POST_CACHE: TieredTTLCache[
    tuple[str, str, str, tuple[str, ...]], "HomeworkDetailObjects"
] = TieredTTLCache(
    "courses.cohort_homework_post_meta",
    ttl_seconds=5.0,
    shared_ttl_seconds=_HOMEWORK_PAGE_TTL_SECONDS,
    invalidated_by_labels=_HOMEWORK_OBJECTS_INVALIDATED_BY,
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


def _cohort_viewer_state_key(
    user_id: int, course_slug: str, cohort_identifier: str, homework_slug: str
) -> str:
    return f"cohort-hw-viewer:v1:{user_id}:{course_slug}:{cohort_identifier}:{homework_slug}"


_COHORT_VIEWER_MEMO_KEY = ("courses.homework_context", "viewer_state")
_COHORT_VIEWER_STAMPS_MEMO_KEY = ("courses.homework_context", "viewer_stamps")


def prefetched_cohort_homework_viewer_state(user: Any) -> CohortHomeworkViewerState | None:
    from core.request_cache import current_memo

    memo = current_memo()
    if memo is None or not getattr(user, "is_authenticated", False):
        return None
    held = memo.get(_COHORT_VIEWER_MEMO_KEY)
    if isinstance(held, tuple) and len(held) == 2 and held[0] == user.pk:
        return held[1]
    return None


def _store_cohort_homework_viewer_state(
    user: Any,
    course_slug: str,
    cohort_identifier: str,
    homework_slug: str,
    state: CohortHomeworkViewerState,
) -> None:
    from core.db_router import request_has_written
    from core.request_cache import current_memo
    from courses.services import learner_state as ls

    if not ls.learner_value_active() or request_has_written():
        return
    memo = current_memo()
    if memo is None:
        return
    memo[_COHORT_VIEWER_MEMO_KEY] = (user.pk, state)
    stamps = memo.get(_COHORT_VIEWER_STAMPS_MEMO_KEY)
    if not isinstance(stamps, tuple) or len(stamps) != 2:
        return
    user_stamp, email_stamp = stamps
    v_key = _cohort_viewer_state_key(user.pk, course_slug, cohort_identifier, homework_slug)
    try:
        ls._backend().set(
            v_key,
            {
                "user_id": user.pk,
                "user_stamp": user_stamp,
                "email_stamp": email_stamp,
                "state": state,
            },
            ls.LEARNER_STATE_TTL_SECONDS,
        )
    except Exception:
        pass


def batch_homework_default_reads(
    entries: Sequence[tuple[SharedTTLCache[Any, Any], Hashable]],
    *,
    user: Any = None,
    versioned_entries: Sequence[tuple[Any, int, Hashable]] = (),
    include_synced_stamps: bool = False,
    include_chrome: bool = True,
    cohort_viewer_key: str | None = None,
) -> None:
    """Batch shared entries, ``LearnerState``, and lapsed chrome in one ``get_many``.

    On a worker whose 5 s process-local chrome caches have lapsed, a render
    would otherwise issue separate ``default.get_many`` round trips for the
    page's shared entry, ``LearnerState``, ``catalogue-synced-stamps``, and
    ``site_context`` (announcement + primary navigation).  Piggybacking all of
    them onto one ``default.get_many`` collapses warm and worker-cold Redis
    reads into a single round trip.
    """

    from core.request_cache import current_memo
    from courses.versioned_cache import _PREFETCH_VERSIONED_MEMO_KEY

    memo = current_memo()
    if memo is None:
        return

    prefetched = memo.get(ttl_cache._PREFETCH_MEMO_KEY)
    already_held = prefetched if isinstance(prefetched, dict) else {}
    prefetched_versioned = memo.get(_PREFETCH_VERSIONED_MEMO_KEY)
    already_held_versioned = prefetched_versioned if isinstance(prefetched_versioned, dict) else {}

    ordered_keys: list[str] = []
    seen_keys: set[str] = set()
    pairs: list[tuple[str, str]] = []
    triples: list[tuple[str, str, str]] = []
    asked_announcement = False
    asked_navigation = False

    def _add_key(name: str) -> None:
        if name not in seen_keys:
            seen_keys.add(name)
            ordered_keys.append(name)

    def _enqueue_pair(cache_obj: SharedTTLCache[Any, Any], cache_key: Hashable) -> bool:
        gen_key = cache_obj._generation_key()
        entry_key = cache_obj._entry_key(cache_key)
        pair = (gen_key, entry_key)
        if pair in already_held:
            return False
        _add_key(gen_key)
        _add_key(entry_key)
        pairs.append(pair)
        return True

    for cache_obj, cache_key in entries:
        _enqueue_pair(cache_obj, cache_key)

    for v_cache, owner_id, cache_key in versioned_entries:
        gen_key = v_cache._generation_key()
        ver_key = v_cache._version_key(owner_id)
        entry_key = v_cache._entry_key(cache_key)
        triple = (gen_key, ver_key, entry_key)
        if triple in already_held_versioned:
            continue
        _add_key(gen_key)
        _add_key(ver_key)
        _add_key(entry_key)
        triples.append(triple)

    if include_synced_stamps:
        try:
            from content import catalogue as _catalogue

            stamps_cache = _catalogue._SYNCED_STAMPS_CACHE
            with stamps_cache._lock:
                local_stamps = stamps_cache._entries.get("all")
            if local_stamps is None or ttl_cache._monotonic() >= local_stamps[0]:
                _enqueue_pair(stamps_cache._shared, "all")
        except Exception:
            pass

    if include_chrome:
        try:
            from core.navigation import navigation_shared_read
            from core.site_settings import announcement_shared_read

            ann = announcement_shared_read()
            if ann is not None and _enqueue_pair(ann[0], ann[1]):
                asked_announcement = True
            nav = navigation_shared_read()
            if nav is not None and _enqueue_pair(nav[0], nav[1]):
                asked_navigation = True
        except Exception:
            pass

    learner_keys: tuple[str, str, str] | None = None
    if (
        user is not None
        and getattr(user, "is_authenticated", False)
        and getattr(user, "pk", None) is not None
    ):
        try:
            from core.db_router import request_has_written
            from courses.services import learner_state as ls

            if (
                ls.learner_value_active()
                and ls.built_learner_state(user) is None
                and not request_has_written()
            ):
                u_key = ls._user_stamp_key(user.pk)
                e_key = ls._email_stamp_key(ls._normalized_email(user))
                s_key = ls._entry_key(user.pk)
                _add_key(u_key)
                _add_key(e_key)
                _add_key(s_key)
                if cohort_viewer_key:
                    _add_key(cohort_viewer_key)
                learner_keys = (u_key, e_key, s_key)
        except Exception:
            learner_keys = None

    if not ordered_keys:
        return

    try:
        found = SharedTTLCache._backend().get_many(ordered_keys)
    except Exception:
        return

    if pairs:
        held = memo.setdefault(ttl_cache._PREFETCH_MEMO_KEY, {})
        for gen_key, entry_key in pairs:
            held[(gen_key, entry_key)] = {
                name: found[name] for name in (gen_key, entry_key) if name in found
            }

    if triples:
        held_versioned = memo.setdefault(_PREFETCH_VERSIONED_MEMO_KEY, {})
        for gen_key, ver_key, entry_key in triples:
            held_versioned[(gen_key, ver_key, entry_key)] = {
                name: found[name] for name in (gen_key, ver_key, entry_key) if name in found
            }

    def _pair_hit(cache_obj: Any, cache_key: Any) -> bool:
        gen_key = cache_obj._generation_key()
        entry_key = cache_obj._entry_key(cache_key)
        raw_entry = found.get(entry_key)
        return (
            isinstance(raw_entry, tuple)
            and len(raw_entry) == 3
            and raw_entry[0] == (found.get(gen_key) or "")
        )

    if asked_announcement:
        try:
            from core.site_settings import _ANNOUNCEMENT_SHARED_CACHE, public_announcement

            if _pair_hit(_ANNOUNCEMENT_SHARED_CACHE, "default"):
                public_announcement()
        except Exception:
            pass

    if asked_navigation:
        try:
            from core.navigation import _NAVIGATION_SHARED_CACHE, public_primary_navigation

            if _pair_hit(_NAVIGATION_SHARED_CACHE, "default"):
                public_primary_navigation()
        except Exception:
            pass

    if learner_keys is not None:
        try:
            from courses.services import learner_state as ls

            u_key, e_key, s_key = learner_keys
            u_stamp = found.get(u_key)
            e_stamp = found.get(e_key)
            memo[_COHORT_VIEWER_STAMPS_MEMO_KEY] = (u_stamp, e_stamp)
            raw_learner = found.get(s_key)
            if (
                isinstance(raw_learner, dict)
                and raw_learner.get("user_id") == user.pk
                and raw_learner.get("user_stamp") == u_stamp
                and raw_learner.get("email_stamp") == e_stamp
                and isinstance(raw_learner.get("state"), ls.LearnerState)
            ):
                memo[ls._MEMO_KEY] = raw_learner["state"]
            else:
                memo[ls._PREFETCH_MISS_MEMO_KEY] = (user.pk, u_stamp, e_stamp)
                if cohort_viewer_key:
                    raw_viewer = found.get(cohort_viewer_key)
                    if (
                        isinstance(raw_viewer, dict)
                        and raw_viewer.get("user_id") == user.pk
                        and raw_viewer.get("user_stamp") == u_stamp
                        and raw_viewer.get("email_stamp") == e_stamp
                        and isinstance(raw_viewer.get("state"), CohortHomeworkViewerState)
                    ):
                        memo[_COHORT_VIEWER_MEMO_KEY] = (user.pk, raw_viewer["state"])
        except Exception:
            pass


def has_prefetched_shared_hit(cache_obj: SharedTTLCache[Any, Any], cache_key: Hashable) -> bool:
    """Whether ``batch_homework_default_reads`` prefetched a live hit for ``cache_key``."""

    from core.request_cache import current_memo

    memo = current_memo()
    if memo is None:
        return False
    held = memo.get(ttl_cache._PREFETCH_MEMO_KEY)
    if not isinstance(held, dict):
        return False
    gen_key = cache_obj._generation_key()
    entry_key = cache_obj._entry_key(cache_key)
    pair_data = held.get((gen_key, entry_key))
    if not isinstance(pair_data, dict):
        return False
    entry = pair_data.get(entry_key)
    generation = pair_data.get(gen_key) or ""
    return (
        isinstance(entry, tuple)
        and len(entry) == 3
        and entry[0] == generation
        and entry[1] == repr(cache_key)
    )


def build_rail_from_modules(
    user: Any,
    module: SharedModule | None,
    modules: Sequence[SharedModule],
    *,
    course_slug: str | None = None,
    read_lessons: dict[int, int] | None = None,
) -> CourseRail:
    """Build ``CourseRail`` from already-cached ``modules`` without touching ``anonymous_pages``."""

    if module is None:
        return CourseRail()
    resolved_course_slug = course_slug or module.curriculum.course.slug
    signed_in = bool(getattr(user, "is_authenticated", False))
    read_ids: frozenset[int] = frozenset()
    read_by_module: dict[int, int] = {}
    if signed_in:
        if read_lessons is not None:
            module_ids = {item.pk for item in modules}
            pairs = [
                (lesson_id, mod_id)
                for lesson_id, mod_id in read_lessons.items()
                if mod_id in module_ids
            ]
            read_ids = frozenset(lesson_id for lesson_id, _ in pairs)
            for _, mod_id in pairs:
                read_by_module[mod_id] = read_by_module.get(mod_id, 0) + 1
        else:
            from courses.services.learner_state import learner_read_lessons, learner_value_active

            if learner_value_active():
                module_ids = {item.pk for item in modules}
                held = learner_read_lessons(user)
                pairs = [
                    (lesson_id, mod_id)
                    for lesson_id, mod_id in held.items()
                    if mod_id in module_ids
                ]
                read_ids = frozenset(lesson_id for lesson_id, _ in pairs)
                for _, mod_id in pairs:
                    read_by_module[mod_id] = read_by_module.get(mod_id, 0) + 1
            else:
                rows = SharedLessonReadState.objects.filter(
                    user=user,
                    shared_lesson__module__curriculum_id=module.curriculum_id,
                    shared_lesson__published=True,
                    shared_lesson__retired_at__isnull=True,
                ).values_list("shared_lesson_id", "shared_lesson__module_id")
                read_ids = frozenset(lesson_id for lesson_id, _ in rows)
                for _, mod_id in rows:
                    read_by_module[mod_id] = read_by_module.get(mod_id, 0) + 1
    items = [
        RailModule(
            module=item,
            number=module_number(item.slug, index) or index,
            url=f"/courses/{resolved_course_slug}/{item.slug}",
            lesson_count=item.lesson_count,  # type: ignore[attr-defined]
            read_count=read_by_module.get(item.pk, 0),
            is_current=item.pk == module.pk,
        )
        for index, item in enumerate(modules, start=1)
    ]
    return CourseRail(
        modules=items,
        lesson_total=sum(item.lesson_count for item in items),
        read_lesson_ids=read_ids,
        signed_in=signed_in,
    )


def prime_module_rail_attempts(
    request: HttpRequest,
    cohort: Cohort | None,
    module_projects: Sequence[Project],
) -> None:
    """Seed ``request._rail_cohort_attempts`` from ``module_projects``.

    ``courses/_shared_module_rail.html`` only renders ``{% rail_attempts module rail_co %}``
    (``unplaced=False``).  When a module places no projects (nearly every
    homework module in production), seeding an empty ``LearnerAttempts`` avoids
    both the ``cohort-projects`` shared-cache lookup and the two ``PeerReview``
    SQL queries ``learner_attempts`` would otherwise run for unplaced cohort
    projects and then discard.
    """

    if cohort is None:
        return
    user = getattr(request, "user", None)
    user_id = getattr(user, "pk", None) if getattr(user, "is_authenticated", False) else None
    key = (cohort.pk, user_id)
    cache_map = getattr(request, "_rail_cohort_attempts", None)
    if cache_map is None:
        cache_map = {}
        request._rail_cohort_attempts = cache_map  # type: ignore[attr-defined]
    if key in cache_map:
        return
    if not module_projects:
        cache_map[key] = LearnerAttempts(projects=[], submissions={}, assigned={}, phases={})
    else:
        cache_map[key] = learner_attempts(user, cohort, list(module_projects))


def _copy_public_answers(
    public_answers: Sequence[tuple[Question, dict[str, Any]]],
) -> list[tuple[Question, dict[str, Any]]]:
    copied: list[tuple[Question, dict[str, Any]]] = []
    for question, processed in public_answers:
        if "options" in processed:
            copied.append((question, {"options": [dict(opt) for opt in processed["options"]]}))
        else:
            copied.append((question, dict(processed)))
    return copied


def homework_navigation_context(
    course: Cohort,
    homework: Homework,
    detail: HomeworkDetailObjects | None = None,
) -> dict[str, object]:
    """Provide the module/breadcrumb context this homework is reached through."""

    if detail is None:
        detail = homework_detail_objects(course.course.slug, homework.slug, course.identifier)
    shared_placement = detail.placement
    shared_homework_module = shared_placement.shared_module if shared_placement else None
    shared_homework_module_lessons = detail.shared_lessons
    solution_url = (
        detail.solution_url_path
        or cohort_url(course, "cohort_homework_solution", homework_slug=homework.slug)
        if _solution_published(detail.solution_publication)
        else ""
    )
    return {
        "solution_url": solution_url,
        "instructions_url": detail.instructions_url or homework_instructions_url(course, homework),
        "homework_module": (
            detail.terminal_module if detail is not None else homework_terminal_module(homework)
        ),
        "shared_homework_module": shared_homework_module,
        "shared_homework_module_lessons": shared_homework_module_lessons,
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
    if detail is not None and detail.public_answers:
        question_answers = _copy_public_answers(detail.public_answers)
    else:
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
    context["registration_campaign"] = (
        detail.registration_campaign if detail is not None else active_campaign_for_cohort(course)
    )

    return context


def public_question_answers(
    questions: list[Question], *, scored: bool = False
) -> list[tuple[Question, dict]]:
    """Each question with its options and no answer key, for a signed-out page."""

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


_RAIL_MODULE_FIELDS = tuple(
    field.attname
    for field in SharedModule._meta.concrete_fields
    if field.name not in RAIL_MODULE_DEFERRED_FIELDS
)
_NAV_LESSON_FIELDS = tuple(
    field.attname
    for field in SharedLesson._meta.concrete_fields
    if field.name not in NAVIGATION_LESSON_DEFERRED_FIELDS
)


def _rail_modules_and_lessons(
    curriculum_id: int,
    target_module_id: int,
    *,
    need_lessons: bool,
) -> tuple[tuple[SharedModule, ...], list[SharedLesson]]:
    """Fetch rail modules (with ``lesson_count``) and target module lessons in one query."""

    rows = (
        SharedModule.objects.filter(
            curriculum_id=curriculum_id,
            published=True,
            retired_at__isnull=True,
        )
        .values(
            *_RAIL_MODULE_FIELDS,
            *(f"lessons__{name}" for name in _NAV_LESSON_FIELDS),
        )
        .order_by("position", "id", "lessons__position", "lessons__id")
    )
    modules_by_id: dict[int, SharedModule] = {}
    lesson_counts: dict[int, int] = {}
    lessons: list[SharedLesson] = []
    seen_lesson_ids: set[int] = set()
    for row in rows:
        mod_id = row["id"]
        if mod_id not in modules_by_id:
            modules_by_id[mod_id] = SharedModule.from_db(
                "default",
                _RAIL_MODULE_FIELDS,
                [row[name] for name in _RAIL_MODULE_FIELDS],
            )
            lesson_counts[mod_id] = 0
        lesson_id = row["lessons__id"]
        if lesson_id is None or lesson_id in seen_lesson_ids:
            continue
        seen_lesson_ids.add(lesson_id)
        if row["lessons__published"] and row["lessons__retired_at"] is None:
            lesson_counts[mod_id] += 1
            if need_lessons and mod_id == target_module_id:
                lessons.append(
                    SharedLesson.from_db(
                        "default",
                        _NAV_LESSON_FIELDS,
                        [row[f"lessons__{name}"] for name in _NAV_LESSON_FIELDS],
                    )
                )
    for mod_id, mod in modules_by_id.items():
        mod.lesson_count = lesson_counts[mod_id]  # type: ignore[attr-defined]
    return tuple(modules_by_id.values()), lessons


def homework_detail_objects(
    course_slug: str,
    homework_slug: str,
    cohort_identifier: str | int | None = None,
    *,
    user: Any = None,
    extra_entries: Sequence[tuple[SharedTTLCache[Any, Any], Hashable]] = (),
    short_circuit_if_hit: Callable[[], bool] | None = None,
    include_chrome: bool = True,
) -> HomeworkDetailObjects:
    scope = _savepoint_scope()
    cohort_id_str = "" if cohort_identifier is None else str(cohort_identifier)
    cache_key = (
        course_slug,
        cohort_id_str,
        homework_slug,
        scope,
    )
    use_post_local = (
        not include_chrome and user is None and not extra_entries and short_circuit_if_hit is None
    )
    if use_post_local:
        with _HOMEWORK_POST_LOCAL_CACHE._lock:
            local_entry = _HOMEWORK_POST_LOCAL_CACHE._entries.get(cache_key)
        if local_entry is not None and ttl_cache._monotonic() < local_entry[0]:
            return local_entry[1]
    viewer_key = (
        _cohort_viewer_state_key(user.pk, course_slug, cohort_id_str, homework_slug)
        if user is not None
        and getattr(user, "is_authenticated", False)
        and getattr(user, "pk", None) is not None
        else None
    )
    batch_homework_default_reads(
        [(_HOMEWORK_OBJECTS_CACHE, cache_key), *extra_entries],
        user=user,
        include_chrome=include_chrome,
        cohort_viewer_key=viewer_key,
    )
    if short_circuit_if_hit is not None and short_circuit_if_hit():
        from django.http import Http404

        raise Http404

    def compute() -> HomeworkDetailObjects:
        lookup: dict[str, object] = {"slug": homework_slug}
        placement_lookup: dict[str, object] = {"terminal_homework__slug": homework_slug}
        if cohort_identifier is None:
            lookup["course__slug"] = course_slug
            placement_lookup["terminal_homework__course__slug"] = course_slug
        else:
            lookup["course__course__slug"] = course_slug
            lookup["course__identifier"] = str(cohort_identifier)
            placement_lookup["terminal_homework__course__course__slug"] = course_slug
            placement_lookup["terminal_homework__course__identifier"] = str(cohort_identifier)

        placement_solution_qs = HomeworkSolution.objects.filter(
            homework_id=OuterRef("terminal_homework_id")
        )
        placement_self_paced_qs = Cohort.objects.filter(
            course_id=OuterRef("terminal_homework__course__course_id"),
            delivery_mode=DeliveryMode.SELF_PACED,
        )
        placement_projects_qs = Project.objects.filter(
            course_id=OuterRef("terminal_homework__course_id"),
            shared_module_id=OuterRef("shared_module_id"),
        ).exclude(state=ProjectState.CLOSED.value)
        placement_lessons_qs = SharedLesson.objects.filter(
            module_id=OuterRef("shared_module_id"),
            published=True,
        )
        placement = (
            CohortSharedModule.objects.filter(**placement_lookup)
            .select_related(
                "terminal_homework",
                "terminal_homework__course__course",
                "terminal_homework__terminal_module",
                "shared_module",
                "shared_module__curriculum",
                "shared_module__curriculum__course",
            )
            .defer(*(f"shared_module__{field}" for field in RAIL_MODULE_DEFERRED_FIELDS))
            .annotate(
                _solution_published=Subquery(placement_solution_qs.values("published")[:1]),
                _solution_publish_at=Subquery(placement_solution_qs.values("publish_at")[:1]),
                _family_runs_self_paced=Exists(placement_self_paced_qs),
                _has_module_projects=Exists(placement_projects_qs),
                _has_shared_lessons=Exists(placement_lessons_qs),
            )
            .first()
        )
        if placement is not None and placement.terminal_homework is not None:
            homework = placement.terminal_homework
            sol_published = getattr(placement, "_solution_published", None)
            sol_publish_at = getattr(placement, "_solution_publish_at", None)
            family_runs_self_paced_flag = bool(getattr(placement, "_family_runs_self_paced", False))
            has_module_projects = bool(getattr(placement, "_has_module_projects", False))
            has_shared_lessons = bool(getattr(placement, "_has_shared_lessons", False))
        else:
            solution_qs = HomeworkSolution.objects.filter(homework_id=OuterRef("pk"))
            self_paced_qs = Cohort.objects.filter(
                course_id=OuterRef("course__course_id"),
                delivery_mode=DeliveryMode.SELF_PACED,
            )
            homework = get_object_or_404(
                Homework.objects.select_related("course__course", "terminal_module").annotate(
                    _solution_published=Subquery(solution_qs.values("published")[:1]),
                    _solution_publish_at=Subquery(solution_qs.values("publish_at")[:1]),
                    _family_runs_self_paced=Exists(self_paced_qs),
                ),
                **lookup,
            )
            placement = None
            sol_published = getattr(homework, "_solution_published", None)
            sol_publish_at = getattr(homework, "_solution_publish_at", None)
            family_runs_self_paced_flag = bool(getattr(homework, "_family_runs_self_paced", False))
            has_module_projects = False
            has_shared_lessons = False

        course = homework.course
        questions = list(Question.objects.filter(homework=homework).order_by("id"))
        shared_module = placement.shared_module if placement is not None else None
        solution_pub = (
            (bool(sol_published), sol_publish_at)
            if sol_published is not None or sol_publish_at is not None
            else None
        )
        registration_campaign = (
            RegistrationCampaign.objects.filter(current_course=course, is_active=True)
            .order_by("id")
            .first()
            if course.requires_registration_approval
            else None
        )
        family_runs_self_paced = course.delivery_mode == DeliveryMode.SELF_PACED or (
            family_runs_self_paced_flag if course.course_id is not None else False
        )
        rail_modules: tuple[SharedModule, ...] = ()
        module_projects: tuple[Project, ...] = ()
        if shared_module is not None and not course.legacy_workspace:
            rail_modules, shared_lessons = _rail_modules_and_lessons(
                shared_module.curriculum_id,
                shared_module.pk,
                need_lessons=has_shared_lessons,
            )
            if has_module_projects:
                module_projects = tuple(
                    Project.objects.filter(course=course, shared_module_id=shared_module.pk)
                    .exclude(state=ProjectState.CLOSED.value)
                    .select_related("course__course", "criteria_set")
                    .order_by("submission_due_date", "pk")
                )
        else:
            shared_lessons = (
                list(
                    SharedLesson.objects.filter(module=shared_module, published=True)
                    .defer(*NAVIGATION_LESSON_DEFERRED_FIELDS)
                    .order_by("position", "id")
                )
                if shared_module is not None and has_shared_lessons
                else []
            )
        canonical_hw_url = cohort_url(course, "cohort_homework", homework_slug=homework.slug)
        solution_url_path = (
            cohort_url(course, "cohort_homework_solution", homework_slug=homework.slug)
            if solution_pub is not None
            else ""
        )
        return HomeworkDetailObjects(
            course=course,
            homework=homework,
            questions=questions,
            placement=placement,
            shared_lessons=shared_lessons,
            solution_publication=solution_pub,
            registration_campaign=registration_campaign,
            rail_modules=rail_modules,
            module_projects=module_projects,
            family_runs_self_paced=family_runs_self_paced,
            instructions_url=homework_instructions_url(course, homework),
            solution_url_path=solution_url_path,
            canonical_homework_url=canonical_hw_url,
            terminal_module=homework_terminal_module(homework),
            public_answers=tuple(public_question_answers(questions, scored=homework.is_scored())),
        )

    # A 404 raises out of ``compute`` and is never cached.
    if use_post_local:
        result = _HOMEWORK_POST_LOCAL_CACHE.get_or_compute(
            cache_key,
            lambda: _HOMEWORK_OBJECTS_CACHE.get_or_compute(cache_key, compute),
        )
    else:
        result = _HOMEWORK_OBJECTS_CACHE.get_or_compute(cache_key, compute)
    from courses.services.module_homework import seed_tiered_cache_local

    seed_tiered_cache_local(_COHORT_HOMEWORK_POST_CACHE, cache_key, result)
    return result


def homework_post_detail_objects(
    course_slug: str,
    homework_slug: str,
    cohort_identifier: str | int | None = None,
) -> HomeworkDetailObjects:
    """Load viewer-independent cohort homework objects for PG classic submit in 1 standby query."""

    from courses.services.module_homework import (
        _PgJsonArraySubquery,
        tiered_get_or_compute_deferred,
    )

    scope = _savepoint_scope()
    cohort_id_str = "" if cohort_identifier is None else str(cohort_identifier)
    cache_key = (course_slug, cohort_id_str, homework_slug, scope)

    with _HOMEWORK_POST_LOCAL_CACHE._lock:
        local_entry = _HOMEWORK_POST_LOCAL_CACHE._entries.get(cache_key)
    if local_entry is not None and ttl_cache._monotonic() < local_entry[0]:
        return local_entry[1]

    def compute() -> HomeworkDetailObjects:
        lookup: dict[str, object] = {"slug": homework_slug}
        if cohort_identifier is None:
            lookup["course__slug"] = course_slug
        else:
            lookup["course__course__slug"] = course_slug
            lookup["course__identifier"] = str(cohort_identifier)

        self_paced_qs = Cohort.objects.filter(
            course_id=OuterRef("course__course_id"),
            delivery_mode=DeliveryMode.SELF_PACED,
        )
        questions_sub = (
            Question.objects.filter(homework_id=OuterRef("pk"))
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
        homework = get_object_or_404(
            Homework.objects.select_related("course__course", "terminal_module").annotate(
                _family_runs_self_paced=Exists(self_paced_qs),
                _questions_json=_PgJsonArraySubquery(questions_sub),
            ),
            **lookup,
        )
        course = homework.course
        raw_questions = _decode_json_payload(getattr(homework, "_questions_json", None)) or []
        questions: list[Question] = []
        for q_raw in raw_questions:
            q = Question(
                id=int(q_raw["id"]),
                homework_id=homework.pk,
                text=q_raw.get("text") or "",
                question_type=q_raw["question_type"],
                answer_type=q_raw.get("answer_type"),
                possible_answers=q_raw.get("possible_answers"),
                source_question_id=q_raw.get("source_question_id"),
                source_option_ids=_decode_json_payload(q_raw.get("source_option_ids")),
                scores_for_correct_answer=int(q_raw.get("scores_for_correct_answer") or 0),
                lesson_id=q_raw.get("lesson_id"),
            )
            q._state.adding = False
            q._state.db = "default"
            Question.homework.field.set_cached_value(q, homework)
            questions.append(q)

        family_runs_self_paced = course.delivery_mode == DeliveryMode.SELF_PACED or (
            bool(getattr(homework, "_family_runs_self_paced", False))
            if course.course_id is not None
            else False
        )
        return HomeworkDetailObjects(
            course=course,
            homework=homework,
            questions=questions,
            family_runs_self_paced=family_runs_self_paced,
            instructions_url=homework_instructions_url(course, homework),
            canonical_homework_url=cohort_url(
                course, "cohort_homework", homework_slug=homework.slug
            ),
            terminal_module=homework_terminal_module(homework),
        )

    return tiered_get_or_compute_deferred(_COHORT_HOMEWORK_POST_CACHE, cache_key, compute)


def _decode_json_payload(value: Any) -> Any:
    if isinstance(value, str):
        import json

        return json.loads(value)
    return value


def _parse_json_datetime(value: Any) -> Any:
    if isinstance(value, str):
        parsed = parse_datetime(value)
        if parsed is not None:
            return parsed
    return value


def load_cohort_homework_viewer_state(
    user: User,
    course: Cohort,
    homework: Homework,
    detail: HomeworkDetailObjects | None = None,
) -> CohortHomeworkViewerState:
    """Load only this cohort homework page's learner rows in one query (PG) or minimal queries."""

    from community_base.homework_steps.models import HomeworkDraft

    from courses.services.learner_state import (
        AnswerSnapshot,
        DraftSnapshot,
        EnrollmentSnapshot,
        SubmissionSnapshot,
    )
    from courses.services.module_homework import _PgJsonArraySubquery
    from courses.views.homework_steps import assignment_key

    email = normalized_user_email(user)
    is_pg = transaction.get_connection().vendor == "postgresql"
    placement = detail.placement if detail is not None else None
    need_rail_reads = placement is not None and not getattr(course, "legacy_workspace", False)
    need_wall_approval = bool(course.requires_registration_approval) and not getattr(
        user, "is_staff", False
    )
    check_self_paced = (
        course.delivery_mode != DeliveryMode.SELF_PACED
        and bool(detail is not None and detail.family_runs_self_paced)
        and not getattr(user, "is_staff", False)
    )
    key = assignment_key(homework)

    annotations: dict[str, Any] = {
        "_enrollment": Subquery(
            Enrollment.objects.filter(student_id=user.pk, course_id=course.pk)
            .annotate(
                payload=JSONObject(
                    id="pk",
                    course_id="course_id",
                    disable_learning_in_public="disable_learning_in_public",
                )
            )
            .values("payload")[:1]
        ),
        "_submission": Subquery(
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
        ),
        "_draft": Subquery(
            HomeworkDraft.objects.filter(user_id=user.pk, assignment_key=key)
            .annotate(
                payload=JSONObject(
                    id="pk",
                    assignment_key="assignment_key",
                    answers="answers",
                    final_fields="final_fields",
                    revision="revision",
                    token="token",
                )
            )
            .values("payload")[:1]
        ),
    }
    if email:
        annotations["_wall_status"] = Subquery(
            CourseRegistration.objects.filter(course_id=course.pk, email_normalized=email)
            .order_by("-updated_at", "-pk")
            .values("status")[:1]
        )
        if need_wall_approval:
            annotations["_wall_approved"] = Exists(
                CourseRegistration.objects.filter(
                    course_id=course.pk,
                    email_normalized=email,
                    status=CourseRegistration.Status.APPROVED,
                )
            )
    if check_self_paced:
        reg_filter = Q(user_id=user.pk) | Q(email_normalized=email) if email else Q(user_id=user.pk)
        annotations["_has_cohort_reg"] = Exists(
            CourseRegistration.objects.filter(reg_filter, course_id=course.pk)
        )
        annotations["_has_self_paced_enr"] = Exists(
            Enrollment.objects.filter(
                student_id=user.pk,
                course__course_id=course.course_id,
                course__delivery_mode=DeliveryMode.SELF_PACED,
            )
        )
    if is_pg:
        annotations["_answers"] = _PgJsonArraySubquery(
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
        if need_rail_reads and placement is not None:
            annotations["_read_lessons"] = _PgJsonArraySubquery(
                SharedLessonReadState.objects.filter(
                    user_id=user.pk,
                    shared_lesson__module__curriculum_id=placement.shared_module.curriculum_id,
                    shared_lesson__published=True,
                    shared_lesson__retired_at__isnull=True,
                )
                .annotate(
                    payload=JSONObject(
                        lesson_id="shared_lesson_id",
                        module_id="shared_lesson__module_id",
                    )
                )
                .values("payload")
            )

    row = (
        User.objects.filter(pk=user.pk).annotate(**annotations).values(*annotations.keys()).first()
        or {}
    )

    enr_data = _decode_json_payload(row.get("_enrollment"))
    enrollment: EnrollmentSnapshot | None = None
    if isinstance(enr_data, dict):
        enrollment = EnrollmentSnapshot(
            id=enr_data["id"],
            course_id=enr_data["course_id"],
            family_id=course.course_id,
            delivery_mode=course.delivery_mode,
            visible=course.visible,
            year=course.year,
            identifier=course.identifier,
            start_date=course.start_date,
            end_date=course.end_date,
            finished=course.finished,
            total_score=0,
            certificate_url=None,
            disable_learning_in_public=bool(enr_data.get("disable_learning_in_public")),
            course_slug=course.slug,
            family_slug=course.course.slug if course.course_id else "",
        )

    sub_data = _decode_json_payload(row.get("_submission"))
    submission: SubmissionSnapshot | None = None
    answers: list[AnswerSnapshot] | None = None
    if isinstance(sub_data, dict):
        submission = SubmissionSnapshot(
            id=sub_data["id"],
            homework_id=sub_data["homework_id"],
            student_id=sub_data["student_id"],
            submitted_at=_parse_json_datetime(sub_data.get("submitted_at")),
            total_score=sub_data.get("total_score") or 0,
            questions_score=sub_data.get("questions_score") or 0,
            faq_score=sub_data.get("faq_score") or 0,
            learning_in_public_score=sub_data.get("learning_in_public_score") or 0,
            homework_link=sub_data.get("homework_link"),
            time_spent_lectures=sub_data.get("time_spent_lectures"),
            time_spent_homework=sub_data.get("time_spent_homework"),
            problems_comments=sub_data.get("problems_comments") or "",
            faq_contribution_url=sub_data.get("faq_contribution_url"),
            learning_in_public_links=_decode_json_payload(sub_data.get("learning_in_public_links")),
        )
        if is_pg:
            raw_answers = _decode_json_payload(row.get("_answers")) or []
            answers = [
                AnswerSnapshot(
                    question_id=item["question_id"],
                    answer_text=item.get("answer_text"),
                    is_correct=bool(item.get("is_correct")),
                )
                for item in raw_answers
            ]
        else:
            answers = [
                AnswerSnapshot(
                    question_id=q_id,
                    answer_text=a_text,
                    is_correct=bool(is_corr),
                )
                for q_id, a_text, is_corr in Answer.objects.filter(submission_id=submission.id)
                .order_by("pk")
                .values_list("question_id", "answer_text", "is_correct")
            ]

    draft_data = _decode_json_payload(row.get("_draft"))
    draft: DraftSnapshot | None = None
    if isinstance(draft_data, dict):
        token_raw = draft_data.get("token")
        draft = DraftSnapshot(
            id=draft_data.get("id"),
            assignment_key=draft_data["assignment_key"],
            answers=_decode_json_payload(draft_data.get("answers")) or {},
            final_fields=_decode_json_payload(draft_data.get("final_fields")) or {},
            revision=draft_data.get("revision") or 0,
            token=UUID(token_raw) if isinstance(token_raw, str) else token_raw,
        )

    wall_blocked = bool(need_wall_approval and (not email or not row.get("_wall_approved")))
    wall_context = {
        "registration_wall": bool(course.requires_registration_approval),
        "registration_wall_blocked": wall_blocked,
        "registration_wall_status": row.get("_wall_status") if email else None,
    }
    is_self_paced_practice = bool(
        check_self_paced
        and enrollment is None
        and not row.get("_has_cohort_reg")
        and row.get("_has_self_paced_enr")
    )

    read_lessons: dict[int, int] = {}
    if need_rail_reads and placement is not None:
        if is_pg:
            raw_reads = _decode_json_payload(row.get("_read_lessons")) or []
            read_lessons = {int(item["lesson_id"]): int(item["module_id"]) for item in raw_reads}
        else:
            read_lessons = dict(
                SharedLessonReadState.objects.filter(
                    user_id=user.pk,
                    shared_lesson__module__curriculum_id=placement.shared_module.curriculum_id,
                    shared_lesson__published=True,
                    shared_lesson__retired_at__isnull=True,
                ).values_list("shared_lesson_id", "shared_lesson__module_id")
            )

    state = CohortHomeworkViewerState(
        enrollment=enrollment,
        submission=submission,
        answers=answers,
        draft=draft,
        wall_context=wall_context,
        is_self_paced_practice=is_self_paced_practice,
        read_lessons=read_lessons,
    )
    return state


def authenticated_homework_context(
    user: User,
    course: Cohort,
    homework: Homework,
    questions: list[Question],
    *,
    create_enrollment: bool = False,
    submission: Submission | None = None,
    submission_loaded: bool = False,
    enrollment: Any = None,
    enrollment_loaded: bool = False,
    answers: list[Answer] | None = None,
    wall_context: dict[str, Any] | None = None,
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
        enrollment, _ = enroll_learner(user, course)
    elif enrollment_loaded:
        pass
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
    context.update(
        wall_context if wall_context is not None else registration_wall_context(course, user)
    )
    context["registration_campaign"] = (
        detail.registration_campaign if detail is not None else active_campaign_for_cohort(course)
    )
    if context["registration_wall_blocked"]:
        context["disabled"] = True
    return AuthenticatedHomeworkContext(
        context=context,
        submission=submission,
        enrollment=enrollment,
        answers=answers,
    )


def _request_enrollment(user: User, course: Cohort) -> tuple[bool, Enrollment | None]:
    """The reader's enrollment for ``course`` when this request already read it."""

    from core.request_cache import current_memo

    memo = current_memo()
    if memo is None or not getattr(user, "is_authenticated", False):
        return False, None
    key = f"courses.viewer_enrollments:{user.pk}"
    if key not in memo:
        return False, None
    return True, next((row for row in memo[key] if row.course_id == course.pk), None)
