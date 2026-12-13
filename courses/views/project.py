import logging
from dataclasses import dataclass

from community_base.coursework.attempt_flow import SUBMIT_PAGE
from community_base.coursework.project_forms import update_commit_action
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.safestring import mark_safe

from core.ttl_cache import SharedTTLCache
from course_management.observability import record_event
from courses.models.cohort import Cohort
from courses.models.project import Project, project_yaml_criteria
from courses.registration_wall import require_registration_approval
from courses.services.attempt_flow import criteria_url, project_rail_context
from courses.services.deadline_availability import project_accepting_submissions
from courses.services.launch_validation import serialize_rows
from courses.services.self_paced import practice_notice
from courses.views import project_page_context
from courses.views.homework_context import _savepoint_scope
from courses.views.project_page_context import (
    project_build_context,
    project_context_submission,
)
from courses.views.project_submission_edit import (
    project_delete_submission,
    project_submit_form,
    project_submit_post,
)
from courses.views.url_utils import canonical_cohort_url_kwargs, get_cohort_or_404

logger = logging.getLogger(__name__)

PROJECT_SUBMISSION_DELETED_MESSAGE = (
    "Your project submission is deleted. You can still make a new submission if you want."
)
PROJECT_SUBMISSION_SAVED_MESSAGE = "Thank you for submitting your project, it is now saved. You can update your submission at any point before the due date."


def project_login_required_response(request: HttpRequest, course: Cohort, project: Project):
    messages.error(
        request,
        "You need to be logged in to submit a project",
        extra_tags="homework",
    )
    return redirect(
        "cohort_project",
        **canonical_cohort_url_kwargs(course),
        project_slug=project.slug,
    )


def closed_project_submission_response(request: HttpRequest, course: Cohort, project: Project):
    messages.error(
        request,
        "Project submission form is closed.",
        extra_tags="homework",
    )
    context = project_build_context(request, course, project)
    return render(request, "projects/project.html", context)


def project_validation_error_response(
    request: HttpRequest,
    course: Cohort,
    project: Project,
    form,
):
    context = project_build_context(request, course, project)
    # The bound shared form re-renders the learner's raw entries with the
    # field errors; its save is the only write path, so a rejected POST
    # leaves nothing behind (audit BE-06).
    context["project_form"] = form
    return render(request, "projects/project.html", context)


def delete_project_submission_response(
    request: HttpRequest,
    course: Cohort,
    project: Project,
):
    project_delete_submission(request, project)
    messages.success(
        request,
        PROJECT_SUBMISSION_DELETED_MESSAGE,
        extra_tags="homework",
    )
    return redirect(
        "cohort_project",
        **canonical_cohort_url_kwargs(course),
        project_slug=project.slug,
    )


def project_validation_failed_event(request: HttpRequest, course: Cohort, project: Project, form):
    record_event(
        "project.validation_failed",
        request=request,
        properties={
            "course_slug": course.course.slug,
            "cohort_identifier": course.identifier,
            "project_slug": project.slug,
            "project_id": project.id,
            "error_count": sum(len(messages) for messages in form.errors.values()),
        },
    )


def save_project_submission_response(
    request: HttpRequest,
    course: Cohort,
    project: Project,
):
    form = project_submit_form(request, project)
    if not form.is_valid():
        project_validation_failed_event(request, course, project, form)
        return project_validation_error_response(
            request,
            course,
            project,
            form,
        )
    try:
        project_submit_post(request, project, form)
    except ValidationError as error:
        form.add_model_errors(error)
        project_validation_failed_event(request, course, project, form)
        return project_validation_error_response(
            request,
            course,
            project,
            form,
        )

    messages.success(
        request,
        PROJECT_SUBMISSION_SAVED_MESSAGE,
        extra_tags="homework",
    )
    return redirect(
        "cohort_project",
        **canonical_cohort_url_kwargs(course),
        project_slug=project.slug,
    )


def handle_project_post(request: HttpRequest, course: Cohort, project: Project):
    if not request.user.is_authenticated:
        return project_login_required_response(request, course, project)

    require_registration_approval(course, request.user)
    return _handle_locked_project_post(request, course, project.pk)


@transaction.atomic
def _handle_locked_project_post(request: HttpRequest, course: Cohort, project_id: int):
    rows = Project.objects.filter(pk=project_id)
    serialize_rows(rows)
    project = rows.get()
    if not project_accepting_submissions(project):
        return closed_project_submission_response(request, course, project)

    action = request.POST.get("action")
    if action == "delete":
        return delete_project_submission_response(
            request,
            course,
            project,
        )
    if action == "update_commit":
        submission = project_context_submission(request.user, project)
        if submission is not None:
            form = project_submit_form(request, project)
            ok, message = update_commit_action(form, submission)
            if not ok:
                if message:
                    messages.error(request, message, extra_tags="homework")
                return project_validation_error_response(
                    request,
                    course,
                    project,
                    form,
                )
            messages.success(
                request,
                "Commit updated to the latest commit on GitHub.",
                extra_tags="homework",
            )
            return redirect(
                "cohort_project",
                **canonical_cohort_url_kwargs(course),
                project_slug=project.slug,
            )

    return save_project_submission_response(
        request,
        course,
        project,
    )


@dataclass(frozen=True)
class ProjectPageObjects:
    course: Cohort
    project: Project
    description_html: str = ""


#: The project page's viewer-independent rows (cohort, project, its criteria
#: set, module, and rendered brief) live in one shared cache entry like the
#: homework page's (``homework_detail_objects``); any write replaces the
#: generation.
_PROJECT_OBJECTS_CACHE: SharedTTLCache[tuple[str, str, str, tuple[str, ...]], ProjectPageObjects] = (
    SharedTTLCache(
        "courses.project_page_objects.v2",
        ttl_seconds=300.0,
        invalidated_by_labels=frozenset(
            {
                "courses.course",
                "courses.cohort",
                "courses.project",
                "courses.sharedmodule",
                "cb_coursework.reviewcriteriaset",
            }
        ),
    )
)


def project_page_objects(course_slug, project_slug, cohort_identifier=None) -> ProjectPageObjects:
    def compute() -> ProjectPageObjects:
        course = get_cohort_or_404(course_slug, cohort_identifier)
        project = get_object_or_404(
            Project.objects.select_related("criteria_set", "shared_module"),
            course=course,
            slug=project_slug,
        )
        project.course = course
        return ProjectPageObjects(
            course=course,
            project=project,
            description_html=str(project_page_context.project_description_html(project)),
        )

    # A 404 raises out of ``compute`` and is never cached.
    return _PROJECT_OBJECTS_CACHE.get_or_compute(
        (
            course_slug,
            "" if cohort_identifier is None else str(cohort_identifier),
            project_slug,
            _savepoint_scope(),
        ),
        compute,
    )


def project_view(request, course_slug, project_slug, cohort_identifier=None):
    if request.method == "POST":
        # A submission reads the rows it writes against fresh.
        course = get_cohort_or_404(course_slug, cohort_identifier)
        project = get_object_or_404(Project, course=course, slug=project_slug)
    else:
        objects = project_page_objects(course_slug, project_slug, cohort_identifier)
        course = objects.course
        project = objects.project
    # The shell's canonical-link context resolves the cohort from the request
    # when it can, instead of re-reading it (1 SQL) for every project render.
    request._resolved_cohort = course  # type: ignore[attr-defined]

    notice = practice_notice(request.user, course)
    if request.method == "POST":
        if notice:
            # Self-paced: practice only, never a ProjectSubmission
            # (owner decision 2026-12-09, courses.services.self_paced).
            return redirect(
                "cohort_project",
                **canonical_cohort_url_kwargs(course),
                project_slug=project.slug,
            )
        return handle_project_post(
            request,
            course,
            project,
        )

    context = project_build_context(
        request,
        course,
        project,
        practice=bool(notice),
        description_html=mark_safe(objects.description_html),
    )
    if notice:
        context["practice_notice"] = notice
    if project_yaml_criteria(project):
        context["project_criteria_url"] = criteria_url(project)
    context.update(project_rail_context(project, page=SUBMIT_PAGE))

    return render(request, "projects/project.html", context)
