import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from accounts.views.account_toggles import parse_truthy_post_flag
from course_management.observability import record_event
from courses.models.cohort import Enrollment
from courses.views.course_enrollment import (
    EnrollmentToggleUpdate,
    update_enrollment_toggle_value,
)
from courses.views.course_leaderboard_breakdown import (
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
    if cohort_identifier is None:
        from courses.views.course_aliases import legacy_leaderboard_breakdown_redirect

        legacy_redirect = legacy_leaderboard_breakdown_redirect(request, course_slug, enrollment_id)
        if legacy_redirect is not None:
            return legacy_redirect
    enrollment = leaderboard_enrollment(
        course_slug,
        enrollment_id,
        cohort_identifier,
    )
    request._resolved_cohort = enrollment.course  # type: ignore[attr-defined]
    context = leaderboard_score_breakdown_context(enrollment, request.user)

    response = render(request, "courses/leaderboard_score_breakdown.html", context)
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
    enrollments = Enrollment.objects.select_related(
        "course__course", "student", "student__learner_profile"
    )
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
@require_POST
def toggle_leaderboard_public_profile_view(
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
    if enrollment.student_id != request.user.id:
        return HttpResponseForbidden("You can only change your own leaderboard profile visibility.")

    raw_value = request.POST.get("display_public_profile")
    if raw_value is None:
        enabled = not enrollment.display_public_profile
    else:
        enabled = parse_truthy_post_flag(raw_value)

    toggle_update = EnrollmentToggleUpdate(
        enrollment=enrollment,
        course=enrollment.course,
        field="display_public_profile",
        enabled=enabled,
    )
    update_enrollment_toggle_value(toggle_update)
    record_event(
        "enrollment.toggle_updated",
        request=request,
        properties={
            "course_slug": enrollment.course.course.slug,
            "cohort_identifier": enrollment.course.identifier,
            "enrollment_id": enrollment.id,
            "field": "display_public_profile",
            "enabled": enabled,
        },
    )
    if enabled:
        messages.success(
            request,
            "Your account profile is now shown on the leaderboard.",
        )
    else:
        messages.success(
            request,
            "Your leaderboard record is back to anonymous.",
        )

    next_url = (request.POST.get("next") or "").strip()
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)

    return redirect(
        "cohort_leaderboard_score_breakdown",
        **canonical_cohort_url_kwargs(enrollment.course),
        enrollment_id=enrollment.id,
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
    response = render(request, "courses/leaderboard_complaint.html", context)
    return response
