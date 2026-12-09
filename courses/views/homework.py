from dataclasses import dataclass
from urllib.parse import urlencode

from community_base.homework_steps.models import HomeworkDraft
from community_base.homework_steps.services import clear_draft
from community_base.homework_steps.views import handle_stepper
from django.http import HttpRequest
from django.shortcuts import redirect, render

from courses.models.cohort import Cohort, DeliveryMode
from courses.models.homework import (
    Homework,
    HomeworkState,
    Question,
    Submission,
)
from courses.registration_wall import registration_wall_blocks_user, require_registration_approval
from courses.services.cohort_url_policy import legacy_workspace
from courses.services.self_paced import practice_notice
from courses.services.module_homework import embedded_homework_enabled, module_homework_path
from courses.views.homework_context import (
    AuthenticatedHomeworkContext,
    authenticated_homework_context,
    homework_detail_build_context_not_authenticated,
    homework_detail_objects,
    homework_shared_module_placement,
)
from courses.views.homework_post_preview import (
    handle_homework_post,
)
from courses.views.homework_states import learner_homework_state
from courses.views.homework_steps import (
    DtcHomeworkStepsAdapter,
    assignment_key,
    build_assignment,
    homework_step_url,
    step_context_query_params,
)
from courses.views.homework_submission import (
    HomeworkPostData,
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


def authenticated_homework_response(data: HomeworkRequestData):
    authenticated_context = authenticated_homework_context(
        user=data.request.user,
        course=data.course,
        homework=data.homework,
        questions=data.questions,
        # A POST submission is the only path that may enroll; a read render
        # of the page must never create an Enrollment as a side effect.
        create_enrollment=data.request.method == "POST",
        submission=data.submission,
        submission_loaded=data.submission_loaded,
    )

    if data.request.method != "POST":
        # Everything the state needs was read above: one Submission, one
        # Enrollment, one draft and the cached questions.
        authenticated_context.context["homework_state"] = learner_homework_state(
            data.request.user,
            data.homework,
            course=data.course,
            enrollment=authenticated_context.enrollment,
            enrollment_loaded=True,
            questions=data.questions,
            submission=authenticated_context.submission,
            submission_loaded=True,
            draft=data.draft,
            draft_loaded=data.draft_loaded,
        )
        response = render(
            data.request,
            "homework/homework.html",
            authenticated_context.context,
        )
        return response

    return authenticated_homework_post_response(
        data,
        authenticated_context,
    )


def authenticated_homework_post_response(
    data: HomeworkRequestData,
    authenticated_context: AuthenticatedHomeworkContext,
):
    post_data = HomeworkPostData(
        request=data.request,
        course=data.course,
        homework=data.homework,
        questions=data.questions,
        submission=authenticated_context.submission,
        enrollment=authenticated_context.enrollment,
    )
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

    if homework.state == HomeworkState.OPEN.value:
        return True
    if Submission.objects.filter(homework=homework, student=user).exists():
        return True
    return (
        homework.state == HomeworkState.CLOSED.value
        and HomeworkDraft.objects.filter(
            user=user, assignment_key=assignment_key(homework)
        ).exists()
    )


def embedded_homework_destination(request, course, homework, homework_step) -> str:
    """The module homework page an open live cohort's homework page now lives at.

    On a course with embedded homework, the bare page of an *open* homework of
    a *live* cohort redirects to the cohort-free module homework page, where
    the questions are answered inline and submitted once.  A closed or scored
    cohort keeps this classic page (read-only, with the learner's
    submission), and so do the stepper's child-step routes and every POST.
    """

    if request.method != "GET" or homework_step is not None:
        return ""
    if homework.state != HomeworkState.OPEN.value or course.delivery_mode != DeliveryMode.LIVE:
        return ""
    if getattr(course, "finished", False):
        return ""
    family = course.course
    if not embedded_homework_enabled(family):
        return ""
    placement = homework_shared_module_placement(homework)
    if placement is None:
        return ""
    return module_homework_path(family, placement.shared_module)


def homework_view(
    request: HttpRequest,
    course_slug: str,
    homework_slug: str,
    cohort_identifier: str | int | None = None,
    homework_step: str | None = None,
):
    detail_objects = homework_detail_objects(
        course_slug,
        homework_slug,
        cohort_identifier,
    )
    course = detail_objects.course
    homework = detail_objects.homework
    questions = detail_objects.questions
    request._resolved_cohort = course  # type: ignore[attr-defined]
    user = request.user

    embedded_destination = embedded_homework_destination(request, course, homework, homework_step)
    if embedded_destination:
        return redirect(embedded_destination)

    if request.method == "POST":
        require_registration_approval(course, user)

    if not user.is_authenticated:
        context = homework_detail_build_context_not_authenticated(
            course=course, homework=homework, questions=questions
        )
        response = render(request, "homework/homework.html", context)
        return response

    notice = practice_notice(user, course)
    if notice:
        # Self-paced: practice only, never a Submission or a leaderboard row
        # (owner decision 2026-12-09, courses.services.self_paced).
        if request.method == "POST":
            return redirect(cohort_url(course, "cohort_homework", homework_slug=homework.slug))
        context = homework_detail_build_context_not_authenticated(
            course=course, homework=homework, questions=questions
        )
        context["practice_notice"] = notice
        return render(request, "homework/homework.html", context)

    is_step_post = request.method == "POST" and "assignment_key" in request.POST
    if legacy_workspace(course) and not is_step_post:
        # A closed cohort of a path-only family is a legacy workspace: the
        # classic one-page form only, never the stepper (a bookmarked step
        # URL lands on the homework page itself).
        if homework_step is not None and request.method == "GET":
            return redirect(cohort_url(course, "cohort_homework", homework_slug=homework.slug))
        return authenticated_homework_response(
            HomeworkRequestData(
                request=request,
                course=course,
                homework=homework,
                questions=questions,
            )
        )
    # `?homework_view=classic` keeps the one-page form reachable for the
    # paths that still post it.
    submission = None
    submission_loaded = False
    draft = None
    draft_loaded = False
    if request.method == "GET" and questions and request.GET.get("homework_view") != "classic":
        if homework.state == HomeworkState.OPEN.value:
            use_stepper = True
        else:
            submission = Submission.objects.filter(homework=homework, student=user).first()
            submission_loaded = True
            if submission is None:
                # The one draft read serves both the stepper choice and, on the
                # classic page, the learner state (``learner_homework_state``).
                draft = (
                    HomeworkDraft.objects.filter(user=user, assignment_key=assignment_key(homework))
                    .only("assignment_key", "answers", "final_fields")
                    .first()
                )
                draft_loaded = True
            use_stepper = submission is not None or (
                homework.state == HomeworkState.CLOSED.value and draft is not None
            )
    else:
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
            query_params = step_context_query_params(request, course)
            step_url_builder = lambda step: homework_step_url(course, homework, step)
            if (
                request.method == "GET"
                and homework_step is None
                and len(request.GET.getlist("homework_step")) == 1
            ):
                bookmarked_step = request.GET["homework_step"]
                valid_steps = {"intro", "review"} | {item.key for item in assignment.questions}
                if bookmarked_step in valid_steps:
                    destination = step_url_builder(bookmarked_step)
                    if query_params:
                        destination = f"{destination}?{urlencode(query_params)}"
                    return redirect(destination)
            return handle_stepper(
                request,
                assignment,
                adapter,
                action=request.path,
                template_name="homework/steps.html",
                step_param="homework_step",
                query_params=query_params,
                route_step=homework_step,
                step_url_builder=step_url_builder,
            )
        except (ValueError, KeyError, IndexError):
            # An old or malformed question binding keeps the working classic
            # form available; it cannot attach a draft to the wrong question.
            if is_step_post:
                raise
    return authenticated_homework_response(request_data)
