import logging
from dataclasses import dataclass

from community_base.coursework.attempt_flow import SUBMIT_PAGE
from community_base.coursework.project_forms import update_commit_action
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.http import HttpRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.safestring import mark_safe

from core.ttl_cache import SharedTTLCache
from course_management.observability import record_event
from courses.models.cohort import Cohort, DeliveryMode, RegistrationCampaign
from courses.models.project import Project, ProjectState, project_yaml_criteria
from courses.models.shared_curriculum import SharedLesson, SharedModule
from courses.registration_wall import require_registration_approval
from courses.services.attempt_flow import criteria_url
from courses.services.course_rail import (
    NAVIGATION_LESSON_DEFERRED_FIELDS,
    RAIL_MODULE_DEFERRED_FIELDS,
)
from courses.services.deadline_availability import project_accepting_submissions
from courses.services.launch_validation import serialize_rows
from courses.services.self_paced import practice_notice
from courses.views import project_page_context
from courses.views.homework_context import (
    _savepoint_scope,
    batch_homework_default_reads,
    build_rail_from_modules,
    prime_module_rail_attempts,
)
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
PROJECT_SUBMISSION_SAVED_MESSAGE = (
    "Thank you for submitting your project, it is now saved. "
    "You can update your submission at any point before the due date."
)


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
    shared_lessons: tuple[SharedLesson, ...] = ()
    rail_modules: tuple[SharedModule, ...] = ()
    module_projects: tuple[Project, ...] = ()
    family_runs_self_paced: bool = False
    registration_campaign: RegistrationCampaign | None = None
    criteria_url: str = ""


#: The project page's viewer-independent rows (cohort, project, its criteria
#: set, module, rail outline/lessons/projects, active campaign, self-paced
#: family flag, and rendered brief) live in one shared cache entry like the
#: homework page's (``homework_detail_objects``); any write replaces the
#: generation.
_PROJECT_OBJECTS_CACHE: SharedTTLCache[
    tuple[str, str, str, tuple[str, ...]], ProjectPageObjects
] = SharedTTLCache(
    "courses.project_page_objects.v3",
    ttl_seconds=300.0,
    invalidated_by_labels=frozenset(
        {
            "courses.course",
            "courses.cohort",
            "courses.project",
            "courses.registrationcampaign",
            "courses.sharedcurriculum",
            "courses.sharedmodule",
            "courses.sharedlesson",
            "cb_coursework.reviewcriteriaset",
        }
    ),
)


def project_page_objects(
    course_slug,
    project_slug,
    cohort_identifier=None,
    *,
    user=None,
) -> ProjectPageObjects:
    cache_key = (
        course_slug,
        "" if cohort_identifier is None else str(cohort_identifier),
        project_slug,
        _savepoint_scope(),
    )
    batch_homework_default_reads([(_PROJECT_OBJECTS_CACHE, cache_key)], user=user)

    def compute() -> ProjectPageObjects:
        lookup: dict[str, object] = {"slug": project_slug}
        if cohort_identifier is None:
            lookup["course__slug"] = course_slug
        else:
            lookup["course__course__slug"] = course_slug
            lookup["course__identifier"] = str(cohort_identifier)
        project = get_object_or_404(
            Project.objects.select_related(
                "course__course",
                "criteria_set",
                "shared_module",
            ).defer(*[f"shared_module__{field}" for field in RAIL_MODULE_DEFERRED_FIELDS]),
            **lookup,
        )
        course = project.course
        shared_module = project.shared_module
        shared_lessons = (
            tuple(
                SharedLesson.objects.filter(module=shared_module, published=True)
                .defer(*NAVIGATION_LESSON_DEFERRED_FIELDS)
                .order_by("position", "id")
            )
            if shared_module is not None
            else ()
        )
        registration_campaign = (
            RegistrationCampaign.objects.filter(current_course=course, is_active=True)
            .order_by("id")
            .first()
        )
        family_runs_self_paced = course.delivery_mode == DeliveryMode.SELF_PACED or (
            Cohort.objects.filter(
                course_id=course.course_id,
                delivery_mode=DeliveryMode.SELF_PACED,
            ).exists()
            if course.course_id is not None
            else False
        )
        rail_modules: tuple[SharedModule, ...] = ()
        module_projects: tuple[Project, ...] = ()
        if shared_module is not None and not course.legacy_workspace:
            published_lessons = Q(lessons__published=True, lessons__retired_at__isnull=True)
            rail_modules = tuple(
                SharedModule.objects.filter(
                    curriculum_id=shared_module.curriculum_id,
                    published=True,
                    retired_at__isnull=True,
                )
                .defer(*RAIL_MODULE_DEFERRED_FIELDS)
                .annotate(lesson_count=Count("lessons", filter=published_lessons))
                .order_by("position", "id")
            )
            module_projects = tuple(
                Project.objects.filter(course=course, shared_module_id=shared_module.pk)
                .exclude(state=ProjectState.CLOSED.value)
                .select_related("course__course", "criteria_set")
                .order_by("submission_due_date", "pk")
            )
        return ProjectPageObjects(
            course=course,
            project=project,
            description_html=str(project_page_context.project_description_html(project)),
            shared_lessons=shared_lessons,
            rail_modules=rail_modules,
            module_projects=module_projects,
            family_runs_self_paced=family_runs_self_paced,
            registration_campaign=registration_campaign,
            criteria_url=criteria_url(project) if project_yaml_criteria(project) else "",
        )

    # A 404 raises out of ``compute`` and is never cached.
    return _PROJECT_OBJECTS_CACHE.get_or_compute(cache_key, compute)


def project_view(request, course_slug, project_slug, cohort_identifier=None):
    objects: ProjectPageObjects | None = None
    if request.method == "POST":
        # A submission reads the rows it writes against fresh.
        course = get_cohort_or_404(course_slug, cohort_identifier)
        project = get_object_or_404(Project, course=course, slug=project_slug)
    else:
        objects = project_page_objects(
            course_slug,
            project_slug,
            cohort_identifier,
            user=request.user,
        )
        course = objects.course
        project = objects.project
    # The shell's canonical-link context resolves the cohort from the request
    # when it can, instead of re-reading it (1 SQL) for every project render.
    request._resolved_cohort = course  # type: ignore[attr-defined]

    if objects is not None:
        notice = practice_notice(
            request.user,
            course,
            family_runs_self_paced=objects.family_runs_self_paced,
        )
    else:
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

    assert objects is not None
    context = project_build_context(
        request,
        course,
        project,
        practice=bool(notice),
        description_html=mark_safe(objects.description_html),
        registration_campaign=objects.registration_campaign,
        registration_campaign_loaded=True,
    )
    if notice:
        context["practice_notice"] = notice
    if objects.criteria_url:
        context["project_criteria_url"] = objects.criteria_url
    if project.shared_module is not None:
        context.update(
            {
                "shared_project_module": project.shared_module,
                "shared_project_module_lessons": list(objects.shared_lessons),
                "legacy_workspace": course.legacy_workspace,
                "attempt_page": SUBMIT_PAGE,
                "current_review_id": None,
            }
        )
        if not course.legacy_workspace:
            context["rail"] = build_rail_from_modules(
                request.user,
                project.shared_module,
                objects.rail_modules,
                course_slug=course.course.slug if course.course_id else None,
            )
            prime_module_rail_attempts(request, course, objects.module_projects)

    return render(request, "projects/project.html", context)
