import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render

from courses.models.cohort import (
    Cohort,
    Enrollment,
)
from courses.views.course_leaderboard_breakdown import (
    breakdown_page_dependencies,
    leaderboard_score_breakdown_context,
)
from courses.views.course_leaderboard_data import leaderboard_context
from courses.views.url_utils import canonical_cohort_url_kwargs, get_cohort_or_404

from .forms import LeaderboardComplaintForm

logger = logging.getLogger(__name__)


def leaderboard_view(request, course_slug: str, cohort_identifier: str | int | None = None):
    course = get_cohort_or_404(course_slug, cohort_identifier)
    request._resolved_cohort = course  # type: ignore[attr-defined]
    page_number = request.GET.get("page")
    context = leaderboard_context(course, request.user, page_number)

    response = render(request, "courses/leaderboard.html", context)
    return response


def leaderboard_score_breakdown_view(
    request,
    course_slug: str,
    enrollment_id: int,
    cohort_identifier: str | int | None = None,
):
    enrollment = leaderboard_enrollment(
        course_slug,
        enrollment_id,
        cohort_identifier,
    )
    request._resolved_cohort = enrollment.course  # type: ignore[attr-defined]
    # core.page_cache.PAGE_DEPENDENCIES_ATTR: an anonymous copy of this page is
    # served only while these leaderboard versions are unchanged.
    request.page_cache_dependencies = breakdown_page_dependencies(enrollment)  # type: ignore[attr-defined]
    context = leaderboard_score_breakdown_context(enrollment, request.user)

    response = render(
        request, "courses/leaderboard_score_breakdown.html", context
    )
    return response


def _save_leaderboard_complaint(form, enrollment, reporter):
    complaint = form.save(commit=False)
    complaint.enrollment = enrollment
    complaint.reporter = reporter
    complaint.save()


def _leaderboard_complaint_post_response(
    request,
    form,
    enrollment,
):
    if not form.is_valid():
        return None

    _save_leaderboard_complaint(form, enrollment, request.user)
    messages.success(
        request,
        "Thanks. The course team will review this leaderboard record.",
    )
    response = redirect(
        "cohort_leaderboard_score_breakdown",
        **canonical_cohort_url_kwargs(enrollment.course),
        enrollment_id=enrollment.id,
    )
    return response


def leaderboard_complaint_context(enrollment, form):
    context = {
        "enrollment": enrollment,
        "course": enrollment.course,
        "course_family": enrollment.course.course,
        "form": form,
    }
    return context


def leaderboard_enrollment(
    course_slug: str,
    enrollment_id: int,
    cohort_identifier: str | int | None = None,
):
    enrollments = Enrollment.objects.select_related("course__course", "student")
    if cohort_identifier is None:
        return get_object_or_404(
            enrollments,
            id=enrollment_id,
            course__slug=course_slug,
        )
    return get_object_or_404(
        enrollments,
        id=enrollment_id,
        course__course__slug=course_slug,
        course__identifier=str(cohort_identifier),
    )


@login_required
def leaderboard_complaint_view(
    request,
    course_slug: str,
    enrollment_id: int,
    cohort_identifier: str | int | None = None,
):
    enrollment = leaderboard_enrollment(
        course_slug,
        enrollment_id,
        cohort_identifier,
    )
    request._resolved_cohort = enrollment.course  # type: ignore[attr-defined]

    if request.method == "POST":
        form = LeaderboardComplaintForm(request.POST)
        response = _leaderboard_complaint_post_response(
            request,
            form,
            enrollment,
        )
        if response is not None:
            return response
    else:
        form = LeaderboardComplaintForm()

    context = leaderboard_complaint_context(enrollment, form)
    response = render(
        request, "courses/leaderboard_complaint.html", context
    )
    return response
