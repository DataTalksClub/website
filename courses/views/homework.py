from dataclasses import dataclass

from community_base.coursework.deadlines import effective_deadline
from community_base.homework_steps.models import HomeworkDraft
from community_base.homework_steps.services import clear_draft
from community_base.homework_steps.views import handle_stepper
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import HttpRequest
from django.shortcuts import redirect, render
from django.utils import timezone

from core import db_router
from course_management.observability import record_event
from courses.models.cohort import Cohort, DeliveryMode, Enrollment
from courses.models.homework import (
    Answer,
    Homework,
    HomeworkState,
    Question,
    Submission,
)
from courses.registration_wall import registration_wall_blocks_user, require_registration_approval
from courses.services.course_rail import course_rail
from courses.services.deadline_availability import homework_accepting_submissions
from courses.services.enrollment import enroll_learner
from courses.services.learner_state import built_learner_state, coalesce_learner_invalidation
from courses.services.module_homework import (
    EnrollmentRace,
    coalesce_post_shared_cache_writes,
    embedded_homework_enabled,
    load_cohort_submission_inputs,
    module_homework_path,
    persist_cohort_submission,
)
from courses.services.self_paced import practice_notice
from courses.views.homework_confirmation import build_homework_update_url
from courses.views.homework_context import (
    _HOMEWORK_OBJECTS_CACHE,
    CohortHomeworkViewerState,
    HomeworkDetailObjects,
    _savepoint_scope,
    _store_cohort_homework_viewer_state,
    authenticated_homework_context,
    build_rail_from_modules,
    has_prefetched_shared_hit,
    homework_detail_build_context_not_authenticated,
    homework_detail_objects,
    homework_post_detail_objects,
    homework_shared_module_placement,
    load_cohort_homework_viewer_state,
    prefetched_cohort_homework_viewer_state,
    prime_module_rail_attempts,
)
from courses.views.homework_post_context import homework_validation_context
from courses.views.homework_post_fields import apply_module_submission_fields
from courses.views.homework_post_preview import (
    closed_homework_submission_response,
    handle_homework_post,
)
from courses.views.homework_states import learner_homework_state
from courses.views.homework_steps import (
    DtcHomeworkStepsAdapter,
    assignment_key,
    build_assignment,
    homework_step_url,
)
from courses.views.homework_submission import (
    HomeworkPostData,
    homework_answers_from_post,
    homework_submission_success_response,
)
from courses.views.url_utils import cohort_url


@dataclass(frozen=True)
class HomeworkRequestData:
    request: HttpRequest
    course: Cohort
    homework: Homework
    questions: list[Question]
    #: Rows ``homework_view`` already read while choosing the stepper; the
    #: ``*_loaded`` flags tell a known ``None`` from "not read yet".
    submission: Submission | None = None
    submission_loaded: bool = False
    draft: HomeworkDraft | None = None
    draft_loaded: bool = False
    #: The cached page objects this request renders from. Carries the
    #: shared-curriculum placement (``None`` for a flat/legacy cohort), the
    #: module lessons and the solution publication.
    detail: HomeworkDetailObjects | None = None
    #: Page-scoped learner rows loaded in one query on a cold/post-submit GET
    #: when ``LearnerState`` missed in ``batch_homework_default_reads``.
    viewer_state: CohortHomeworkViewerState | None = None
    canonical_url: str = ""


DISPATCHED_MODULE_HOMEWORK_VIEW = "courses.views.module_homework.module_homework_view"


def _homework_rail(
    request: HttpRequest,
    course: Cohort,
    placement,
    detail: HomeworkDetailObjects | None = None,
    *,
    read_lessons: dict[int, int] | None = None,
):
    """The module rail for the homework template, built once in the view.

    ``courses/_shared_module_rail.html`` draws this rail through the
    ``course_rail_outline`` tag, which reuses a ``rail`` already in the
    context instead of rebuilding it -- its shared-curriculum lookup and
    per-module reverses -- inside the outermost template render.
    """

    if placement is None or getattr(course, "legacy_workspace", False):
        return None
    if detail is not None:
        prime_module_rail_attempts(request, course, detail.module_projects)
        return build_rail_from_modules(
            request.user,
            placement.shared_module,
            detail.rail_modules,
            course_slug=course.course.slug if getattr(course, "course_id", None) else None,
            read_lessons=read_lessons,
        )
    return course_rail(request.user, placement.shared_module)


def _homework_practice_notice(
    user,
    course: Cohort,
    detail: HomeworkDetailObjects | None = None,
) -> str:
    """Use the cohort family flag already read with the homework."""

    return practice_notice(
        user,
        course,
        family_runs_self_paced=detail.family_runs_self_paced if detail is not None else None,
    )


def _try_dispatched_module_step_page_cache(request: HttpRequest):
    """Serve a stored anonymous stepped module-homework page before querying ``Homework``.

    ``/courses/<family>/<module>/homework/<step>`` resolves to ``cohort_homework``
    (``homework_view``) and is stored by ``AnonymousPageCacheMiddleware`` under
    ``request.cache_view_override`` (``module_homework_view``).  Pre-view lookup
    only checks ``homework_view``, so without checking the dispatched key here
    every anonymous stepped module-homework request would miss the page cache,
    run a failing ``Homework`` SQL query, and re-render.
    """

    from core import page_cache
    from core.access_log_context import PAGE_CACHE_ENVIRON_KEY

    if request.method != "GET" or request.META.get(PAGE_CACHE_ENVIRON_KEY) != "miss":
        return None
    request.cache_view_override = DISPATCHED_MODULE_HOMEWORK_VIEW  # type: ignore[attr-defined]
    key = page_cache.lookup_key(request)
    if key is not None:
        match = getattr(request, "resolver_match", None)
        kwargs = getattr(match, "kwargs", None)
        candidates = [
            (
                key,
                page_cache.view_families(DISPATCHED_MODULE_HOMEWORK_VIEW, kwargs),
                DISPATCHED_MODULE_HOMEWORK_VIEW not in page_cache.COUNT_FREE_VIEWS,
                DISPATCHED_MODULE_HOMEWORK_VIEW,
            )
        ]
        served = page_cache.cached_response_for_candidates(candidates)
        if served is not None:
            hit, served_key, view_path = served
            if hit.headers.get("X-Page-Cache") == "STALE":
                request.META[PAGE_CACHE_ENVIRON_KEY] = "stale"
                original_query = request.META.get("QUERY_STRING", "")
                canonical = page_cache._canonical_raw_query(view_path, original_query) or ""
                page_cache.queue_stale_refresh(
                    served_key,
                    request.path_info + (f"?{canonical}" if canonical else ""),
                )
            else:
                request.META[PAGE_CACHE_ENVIRON_KEY] = "hit"
            page_cache._record_recent_path(request)
            setattr(request, page_cache.PAGE_TTL_CAP_ATTR, 0)
            return hit
    if hasattr(request, "cache_view_override"):
        delattr(request, "cache_view_override")
    return None


def authenticated_homework_response(data: HomeworkRequestData):
    if data.request.method == "POST":
        return authenticated_homework_post_light(data)
    viewer_state = data.viewer_state
    if viewer_state is not None:
        authenticated_context = authenticated_homework_context(
            user=data.request.user,
            course=data.course,
            homework=data.homework,
            questions=data.questions,
            submission=viewer_state.submission,
            submission_loaded=True,
            enrollment=viewer_state.enrollment,
            enrollment_loaded=True,
            answers=viewer_state.answers,
            wall_context=viewer_state.wall_context,
            detail=data.detail,
        )
        draft = viewer_state.draft
        draft_loaded = True
        read_lessons: dict[int, int] | None = viewer_state.read_lessons
    else:
        authenticated_context = authenticated_homework_context(
            user=data.request.user,
            course=data.course,
            homework=data.homework,
            questions=data.questions,
            submission=data.submission,
            submission_loaded=data.submission_loaded,
            detail=data.detail,
        )
        # Everything the state needs was read above: one Submission, one
        # Enrollment, one answers list, one draft and the cached questions.
        draft = data.draft
        draft_loaded = data.draft_loaded
        if not draft_loaded:
            from courses.services.learner_state import learner_value_active

            if learner_value_active():
                from courses.services.learner_state import learner_drafts
                from courses.views.homework_steps import assignment_key

                draft = learner_drafts(data.request.user).get(assignment_key(data.homework))
                draft_loaded = True
        read_lessons = None
    authenticated_context.context["homework_state"] = learner_homework_state(
        data.request.user,
        data.homework,
        course=data.course,
        enrollment=authenticated_context.enrollment,
        enrollment_loaded=True,
        questions=data.questions,
        submission=authenticated_context.submission,
        submission_loaded=True,
        answers=authenticated_context.answers,
        draft=draft,
        draft_loaded=draft_loaded,
    )
    authenticated_context.context["rail"] = _homework_rail(
        data.request,
        data.course,
        data.detail.placement if data.detail else None,
        detail=data.detail,
        read_lessons=read_lessons,
    )
    response = render(
        data.request,
        "homework/homework.html",
        authenticated_context.context,
    )
    return response


def _authenticated_homework_post_postgresql(data: HomeworkRequestData):
    """Coalesced PostgreSQL submit for classic cohort homework POST (<=2 primary SQL)."""

    if not homework_accepting_submissions(data.homework):
        record_event(
            "homework.submission_rejected",
            request=data.request,
            properties={
                "course_slug": data.course.slug,
                "homework_slug": data.homework.slug,
                "homework_id": data.homework.id,
                "reason": "closed",
                "state": data.homework.state,
            },
        )
        return closed_homework_submission_response(
            data.request,
            data.course,
            data.homework,
        )

    user = data.request.user
    raw_links = (
        data.request.POST.getlist("learning_in_public_links[]")
        if data.homework.learning_in_public_cap > 0
        else None
    )
    has_non_blank_links = bool(raw_links and any(link.strip() for link in raw_links))
    family_runs_self_paced = bool(data.detail and data.detail.family_runs_self_paced)
    final_fields = {
        "homework_url": data.request.POST.get("homework_url", ""),
        "time_spent_lectures": data.request.POST.get("time_spent_lectures", ""),
        "time_spent_homework": data.request.POST.get("time_spent_homework", ""),
        "problems_comments": data.request.POST.get("problems_comments", ""),
        "faq_contribution_url": data.request.POST.get("faq_contribution_url", ""),
    }

    last_inputs = None
    for attempt in range(2):
        try:
            locked_hw, inputs = load_cohort_submission_inputs(
                data.homework,
                user,
                family_runs_self_paced=family_runs_self_paced,
                check_used_links=has_non_blank_links,
                using="default" if attempt > 0 else None,
            )
            last_inputs = inputs
            if locked_hw is None or inputs is None:
                if attempt == 0 and "replica" in db_router.settings.DATABASES:
                    continue
                return closed_homework_submission_response(data.request, data.course, data.homework)
            if not inputs.wall_clear:
                if attempt == 0 and "replica" in db_router.settings.DATABASES:
                    continue
                raise PermissionDenied("Registration approval is required before submitting.")
            if inputs.is_self_paced_practice:
                if attempt == 0 and "replica" in db_router.settings.DATABASES:
                    continue
                return redirect(
                    data.canonical_url
                    or cohort_url(data.course, "cohort_homework", homework_slug=data.homework.slug)
                )
            if not homework_accepting_submissions(locked_hw):
                if attempt == 0 and "replica" in db_router.settings.DATABASES:
                    continue
                return closed_homework_submission_response(data.request, data.course, data.homework)
            submission = inputs.submission
            apply_module_submission_fields(
                locked_hw,
                submission,
                final_fields,
                raw_links,
                inputs.used_links,
            )
            answers_dict = homework_answers_from_post(data.request)
            answers = [
                Answer(
                    submission=submission,
                    question=question,
                    answer_text=answers_dict.get(f"answer_{question.id}"),
                )
                for question in data.questions
            ]
            update_url = (
                build_homework_update_url(data.request, data.course, data.homework)
                if getattr(user, "email", "")
                else ""
            )
            was_update = persist_cohort_submission(
                inputs,
                answers,
                draft_key=assignment_key(locked_hw),
                update_url=update_url,
            )
        except EnrollmentRace:
            has_non_blank_links = has_non_blank_links or bool(data.homework.learning_in_public_cap)
            continue
        except ValidationError as error:
            record_event(
                "homework.validation_failed",
                request=data.request,
                properties={
                    "course_slug": data.course.slug,
                    "homework_slug": data.homework.slug,
                    "homework_id": data.homework.id,
                    "error_count": len(error.messages),
                },
            )
            post_data = HomeworkPostData(
                request=data.request,
                course=data.course,
                homework=data.homework,
                questions=data.questions,
                submission=last_inputs.submission
                if last_inputs and last_inputs.is_update
                else None,
                enrollment=(
                    last_inputs.enrollment
                    if last_inputs is not None
                    else Enrollment(student=user, course=data.course)
                ),
            )
            return render(
                data.request,
                "homework/homework.html",
                homework_validation_context(data=post_data, error=error),
            )
        record_event(
            "homework.submitted",
            request=data.request,
            properties={
                "course_slug": data.course.slug,
                "homework_slug": data.homework.slug,
                "homework_id": data.homework.id,
                "submission_id": submission.id,
                "enrollment_id": submission.enrollment_id,
                "is_update": bool(was_update) if was_update is not None else inputs.is_update,
                "question_count": len(data.questions),
            },
        )
        return homework_submission_success_response(
            data.request,
            data.course,
            data.homework,
        )
    return closed_homework_submission_response(data.request, data.course, data.homework)


def authenticated_homework_post_light(data: HomeworkRequestData):
    """The classic-form submit without the render-only reads.

    A successful submit redirects, so the page context (answers, navigation,
    campaign, wall display flags) it would have built is thrown away; the
    failure path builds its own from the POST. The write reads the current
    submission under the homework lock and reuses it for validation errors.
    """

    if transaction.get_connection().vendor == "postgresql":
        return _authenticated_homework_post_postgresql(data)
    with coalesce_learner_invalidation():
        enrollment, _ = enroll_learner(data.request.user, data.course)
        post_data = HomeworkPostData(
            request=data.request,
            course=data.course,
            homework=data.homework,
            questions=data.questions,
            submission=None,
            enrollment=enrollment,
        )
        return authenticated_homework_post_result(data, post_data)


def authenticated_homework_post_result(
    data: HomeworkRequestData,
    post_data: HomeworkPostData,
):
    post_result = handle_homework_post(post_data)
    if not isinstance(post_result, dict):
        if post_result.status_code in (301, 302, 303):
            clear_draft(data.request.user, assignment_key(data.homework))
        return post_result

    response = render(data.request, "homework/homework.html", post_result)
    return response


def stepper_shows_homework(user, homework) -> bool:
    """Whether this learner reads the homework as the stepper.

    Open homework always does. Closed and scored homework does once there is
    something of the learner's to show: the accepted submission (read-only,
    with each question's result once scored) or, for a closed homework, a
    draft saved while it was open. Otherwise the one-notice classic page
    stays: DTC parks unpublished homework as closed, so its questions are
    never previewed, and a scored homework's public answer key lives there.
    """

    if homework_accepting_submissions(homework):
        return True
    if Submission.objects.filter(homework=homework, student=user).exists():
        return True
    return (
        homework.state == HomeworkState.CLOSED.value
        and HomeworkDraft.objects.filter(
            user=user, assignment_key=assignment_key(homework)
        ).exists()
    )


def embedded_homework_destination(
    request, course, homework, homework_step, placement=None, *, placement_loaded: bool = False
) -> str:
    """The module homework page a current live cohort's homework page now lives at.

    On a course with embedded homework, every GET of a homework page (and of
    its old step URLs) of a live, unfinished cohort whose homework closes a
    shared module redirects to the cohort-free module homework page, where the
    text and the inline answers are one page.  A finished cohort keeps this
    classic page (read-only, with the learner's submission and answers), and
    so does ``?homework_view=classic`` (the practice archive link) and every
    POST.

    ``placement`` is the homework's shared-curriculum placement when the
    caller already holds it (the cached page objects); otherwise it is read
    here.
    """

    if request.method != "GET" or request.GET.get("homework_view") == "classic":
        return ""
    if course.delivery_mode != DeliveryMode.LIVE or getattr(course, "finished", False):
        return ""
    family = course.course
    if not embedded_homework_enabled(family):
        return ""
    if not placement_loaded:
        placement = homework_shared_module_placement(homework)
    if placement is None:
        return ""
    return module_homework_path(family, placement.shared_module)


def legacy_homework_destination(
    request, course, homework, cohort_identifier, *, canonical_url: str = ""
) -> str:
    """The canonical URL a GET of the legacy ``/courses/<slug>-<year>/homework/...`` moves to.

    The edition-slug shape answered 200 next to the canonical
    ``/courses/<family>/<cohort>/homework/<slug>`` and doubled the crawl
    surface (intake 2a615bbd).  A GET (or HEAD) of it, step URLs included,
    now moves permanently to the canonical page with its query; a POST from a
    form opened on the old URL is still accepted where it is.
    """

    if cohort_identifier is not None or request.method not in {"GET", "HEAD"}:
        return ""
    if getattr(course, "course_id", None) is None:
        return ""
    destination = canonical_url or cohort_url(
        course, "cohort_homework", homework_slug=homework.slug
    )
    query = request.META.get("QUERY_STRING", "")
    return f"{destination}?{query}" if query else destination


def _cap_page_cache_at_deadline(request: HttpRequest, homework: Homework) -> None:
    """A stored anonymous copy must not outlive the deadline its notice reads."""

    from core.page_cache import PAGE_TTL_CAP_ATTR

    if homework.due_date is None:
        return
    remaining = int((effective_deadline(homework.due_date) - timezone.now()).total_seconds())
    if remaining > 0:
        setattr(request, PAGE_TTL_CAP_ATTR, remaining)


def homework_view(
    request: HttpRequest,
    course_slug: str,
    homework_slug: str,
    cohort_identifier: str | int | None = None,
    homework_step: str | None = None,
):
    if request.method == "POST":
        with coalesce_post_shared_cache_writes():
            return _homework_view_impl(
                request,
                course_slug,
                homework_slug,
                cohort_identifier=cohort_identifier,
                homework_step=homework_step,
            )
    return _homework_view_impl(
        request,
        course_slug,
        homework_slug,
        cohort_identifier=cohort_identifier,
        homework_step=homework_step,
    )


def _homework_view_impl(
    request: HttpRequest,
    course_slug: str,
    homework_slug: str,
    cohort_identifier: str | int | None = None,
    homework_step: str | None = None,
):
    from django.http import Http404

    may_dispatch_module_step = cohort_identifier is not None and homework_step is None
    checked_dispatched_page_cache = False
    dispatched_step = None
    checked_module = False
    if (
        may_dispatch_module_step
        and request.method == "GET"
        and not request.user.is_authenticated
        and not str(cohort_identifier).isdigit()
    ):
        checked_dispatched_page_cache = True
        cached_step = _try_dispatched_module_step_page_cache(request)
        if cached_step is not None:
            return cached_step

    # One shared entry holds every viewer-independent row (objects, placement,
    # lessons, solution publication, campaign, rail outline): a single batched
    # ``default.get_many`` per GET, and a 404 raises out of the compute before
    # anything is stored.  On ambiguous ``<family>/<segment>/homework/<tail>``
    # GETs, the module-homework bundle rides the same ``default.get_many`` and
    # short-circuits out before touching ``courses_homework`` when warm.
    try:
        if request.method == "POST":
            if may_dispatch_module_step and "assignment_key" not in request.POST:
                segment = str(cohort_identifier)
                if (
                    "draft_token" in request.POST
                    or "intent" in request.POST
                    or "next_step" in request.POST
                ):
                    from courses.views.module_homework import dispatch_module_homework_step

                    checked_module = True
                    dispatched_step = dispatch_module_homework_step(
                        request, course_slug, segment, homework_slug
                    )
                    if dispatched_step is not None:
                        return dispatched_step
            if (
                "assignment_key" not in request.POST
                and request.user.is_authenticated
                and transaction.get_connection().vendor == "postgresql"
            ):
                detail_objects = homework_post_detail_objects(
                    course_slug,
                    homework_slug,
                    cohort_identifier,
                )
            else:
                detail_objects = homework_detail_objects(
                    course_slug,
                    homework_slug,
                    cohort_identifier,
                    include_chrome=False,
                )
        elif may_dispatch_module_step:
            from courses.views.module_homework import (
                dispatch_module_homework_step,
                has_prefetched_module_homework_bundle,
                module_homework_bundle_cache_entry,
            )

            segment = str(cohort_identifier)

            def dispatch_if_module() -> bool:
                nonlocal checked_module, dispatched_step
                if has_prefetched_module_homework_bundle(course_slug, segment):
                    return True
                detail_key = (course_slug, segment, homework_slug, _savepoint_scope())
                if (
                    request.method == "GET"
                    and not segment.isdigit()
                    and not has_prefetched_shared_hit(_HOMEWORK_OBJECTS_CACHE, detail_key)
                ):
                    # The family cannot reuse one identifier for a cohort and
                    # module. Let the module bundle resolve the usual slug-shaped
                    # step on a cold miss before querying cohort homework.
                    checked_module = True
                    dispatched_step = dispatch_module_homework_step(
                        request, course_slug, segment, homework_slug
                    )
                return dispatched_step is not None

            detail_objects = homework_detail_objects(
                course_slug,
                homework_slug,
                cohort_identifier,
                user=request.user,
                extra_entries=(module_homework_bundle_cache_entry(course_slug, segment),),
                short_circuit_if_hit=dispatch_if_module,
            )
        else:
            detail_objects = homework_detail_objects(
                course_slug,
                homework_slug,
                cohort_identifier,
                user=request.user,
            )
    except Http404:
        # ``<family>/<segment>/homework/<tail>`` matches both a cohort's
        # homework (``<cohort>/homework/<hw_slug>``) and a shared module's
        # stepped homework subpart (``<module>/homework/<step>``).  A module
        # slug can never collide with a cohort identifier in the same family,
        # so the module answers only when it owns the segment.
        if dispatched_step is not None:
            return dispatched_step
        if may_dispatch_module_step and not checked_module:
            if not checked_dispatched_page_cache:
                cached_step = _try_dispatched_module_step_page_cache(request)
                if cached_step is not None:
                    return cached_step
            from courses.views.module_homework import dispatch_module_homework_step

            response = dispatch_module_homework_step(
                request, course_slug, str(cohort_identifier), homework_slug
            )
            if response is not None:
                return response
        raise
    course = detail_objects.course
    homework = detail_objects.homework
    questions = detail_objects.questions
    placement = detail_objects.placement
    canonical_hw_url = detail_objects.canonical_homework_url or cohort_url(
        course, "cohort_homework", homework_slug=homework.slug
    )
    request._resolved_cohort = course  # type: ignore[attr-defined]
    user = request.user

    embedded_destination = embedded_homework_destination(
        request, course, homework, homework_step, placement, placement_loaded=True
    )
    if embedded_destination:
        return redirect(embedded_destination)

    legacy_destination = legacy_homework_destination(
        request, course, homework, cohort_identifier, canonical_url=canonical_hw_url
    )
    if legacy_destination:
        return redirect(legacy_destination, permanent=True)

    is_step_post = request.method == "POST" and "assignment_key" in request.POST
    coalesced_pg_post = (
        request.method == "POST"
        and not is_step_post
        and user.is_authenticated
        and transaction.get_connection().vendor == "postgresql"
    )

    if request.method == "POST" and not coalesced_pg_post:
        require_registration_approval(course, user)

    if not user.is_authenticated:
        _cap_page_cache_at_deadline(request, homework)
        context = homework_detail_build_context_not_authenticated(
            course=course,
            homework=homework,
            questions=questions,
            detail=detail_objects,
        )
        context["rail"] = _homework_rail(request, course, placement, detail=detail_objects)
        response = render(request, "homework/homework.html", context)
        return response

    viewer_state: CohortHomeworkViewerState | None = None
    if coalesced_pg_post:
        if course.delivery_mode == DeliveryMode.SELF_PACED and not user.is_staff:
            return redirect(canonical_hw_url)
        notice = ""
    elif (
        request.method == "GET"
        and built_learner_state(user) is None
        and not (course.delivery_mode == DeliveryMode.SELF_PACED and not user.is_staff)
    ):
        viewer_state = prefetched_cohort_homework_viewer_state(user)
        if viewer_state is None:
            viewer_state = load_cohort_homework_viewer_state(user, course, homework, detail_objects)
            _store_cohort_homework_viewer_state(
                user,
                course_slug,
                "" if cohort_identifier is None else str(cohort_identifier),
                homework_slug,
                viewer_state,
            )
        notice = (
            _homework_practice_notice(user, course, detail_objects)
            if viewer_state.is_self_paced_practice
            else ""
        )
    else:
        notice = _homework_practice_notice(user, course, detail_objects)

    if notice:
        # Self-paced: practice only, never a Submission or a leaderboard row
        # (owner decision 2026-12-09, courses.services.self_paced).
        if request.method == "POST":
            return redirect(canonical_hw_url)
        context = homework_detail_build_context_not_authenticated(
            course=course,
            homework=homework,
            questions=questions,
            detail=detail_objects,
        )
        context["practice_notice"] = notice
        context["rail"] = _homework_rail(request, course, placement, detail=detail_objects)
        return render(request, "homework/homework.html", context)

    if request.method == "GET" and homework_step is not None:
        return redirect(canonical_hw_url)
    if course.legacy_workspace and not is_step_post:
        # A closed shared-curriculum cohort is a legacy workspace: the
        # classic one-page form only, never the stepper (a bookmarked step
        # URL lands on the homework page itself).
        return authenticated_homework_response(
            HomeworkRequestData(
                request=request,
                course=course,
                homework=homework,
                questions=questions,
                detail=detail_objects,
                viewer_state=viewer_state,
                canonical_url=canonical_hw_url,
            )
        )
    # The one-page form is the only homework page (owner, 2026-12-09: no step
    # pills, no "Step N of M", no toggle to an all-in-one form).  A bookmarked
    # step URL lands on the page itself; a step POST from a tab opened before
    # this change is still accepted by the stepper handler below.
    submission = None
    submission_loaded = False
    draft = None
    draft_loaded = False
    use_stepper = is_step_post
    request_data = HomeworkRequestData(
        request=request,
        course=course,
        homework=homework,
        questions=questions,
        submission=submission,
        submission_loaded=submission_loaded,
        draft=draft,
        draft_loaded=draft_loaded,
        detail=detail_objects,
        viewer_state=viewer_state,
        canonical_url=canonical_hw_url,
    )
    if use_stepper and not registration_wall_blocks_user(course, user):
        try:
            assignment = build_assignment(
                request=request,
                course=course,
                homework=homework,
                questions=questions,
                submission=submission,
                submission_loaded=submission_loaded,
            )
            adapter = DtcHomeworkStepsAdapter(course, homework, questions, wall_checked_clear=True)

            def step_url_builder(step: str) -> str:
                return homework_step_url(course, homework, step)

            if (
                request.method == "GET"
                and homework_step is None
                and len(request.GET.getlist("homework_step")) == 1
            ):
                bookmarked_step = request.GET["homework_step"]
                valid_steps = {"intro", "review"} | {item.key for item in assignment.questions}
                if bookmarked_step in valid_steps:
                    return redirect(step_url_builder(bookmarked_step))
            return handle_stepper(
                request,
                assignment,
                adapter,
                action=request.path,
                template_name="homework/steps.html",
                step_param="homework_step",
                route_step=homework_step,
                step_url_builder=step_url_builder,
            )
        except (ValueError, KeyError, IndexError):
            # An old or malformed question binding keeps the working classic
            # form available; it cannot attach a draft to the wrong question.
            if is_step_post:
                raise
    return authenticated_homework_response(request_data)
