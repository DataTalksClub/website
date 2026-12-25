import logging
from dataclasses import dataclass

from community_base.coursework.attempt_flow import SUBMIT_PAGE
from community_base.coursework.project_forms import update_commit_action
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.http import HttpRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.safestring import mark_safe

from accounts.session_store import combined_cycle_write
from core.ttl_cache import SharedTTLCache
from course_management.observability import record_event
from courses.models.cohort import Cohort, DeliveryMode, RegistrationCampaign
from courses.models.project import Project, ProjectState, project_yaml_criteria
from courses.models.shared_curriculum import SharedLesson, SharedModule
from courses.services.attempt_flow import (
    criteria_url,
    has_project_guide,
    is_mediagen_research_project,
    public_review_criteria,
)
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
from courses.views.project_eval_submit_save import lock_project_rows
from courses.views.project_page_context import project_build_context
from courses.views.project_submission_edit import (
    project_delete_submission,
    project_post_has_access,
    project_post_rows,
    project_submit_form,
    project_submit_post,
)
from courses.views.url_utils import canonical_cohort_url_kwargs

logger = logging.getLogger(__name__)

PROJECT_SUBMISSION_DELETED_MESSAGE = (
    "Your project submission is deleted. You can still make a new submission if you want."
)
# What comes next (until when it can be changed, peer review) is the page's
# state notice, right under this message.
PROJECT_SUBMISSION_SAVED_MESSAGE = "Thank you for submitting your project."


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


@transaction.atomic
def handle_project_post(request: HttpRequest, course_slug, project_slug, cohort_identifier):
    rows = project_post_rows(request.user, course_slug, project_slug, cohort_identifier)
    if request.user.is_authenticated:
        rows = lock_project_rows(rows)
    project = get_object_or_404(rows)
    course = project.course
    request._resolved_cohort = course  # type: ignore[attr-defined]
    if not request.user.is_authenticated:
        return project_login_required_response(request, course, project)
    if not project_post_has_access(project, request.user):
        return redirect(
            "cohort_project",
            **canonical_cohort_url_kwargs(course),
            project_slug=project.slug,
        )
    if not combined_cycle_write("default"):
        # SQLite has no row locks. Serialize with the same write lock as
        # the lifecycle services and refresh the state before editing.
        serialize_rows(Project.objects.filter(pk=project.pk))
        project.refresh_from_db(from_queryset=Project.objects.select_related("course__course"))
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
        form = project_submit_form(request, project)
        submission = form.submission
        if submission is not None:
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
    "courses.project_page_objects.v4",
    ttl_seconds=300.0,
    invalidated_by_labels=frozenset(
        {
            "courses.course",
            "courses.cohort",
            "courses.project",
            "courses.registrationcampaign",
            "courses.reviewcriteria",
            "courses.projectcriteriaassignment",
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
            )
            .annotate(
                family_has_practice=Exists(
                    Cohort.objects.filter(
                        course_id=OuterRef("course__course_id"),
                        delivery_mode=DeliveryMode.SELF_PACED,
                    )
                )
            )
            .defer(*[f"shared_module__{field}" for field in RAIL_MODULE_DEFERRED_FIELDS]),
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
        # Only an approval wall can render the registration campaign.
        registration_campaign = (
            RegistrationCampaign.objects.filter(current_course=course, is_active=True)
            .order_by("id")
            .first()
            if course.requires_registration_approval
            else None
        )
        family_runs_self_paced = project.family_has_practice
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
        has_criteria = bool(project_yaml_criteria(project))
        if not has_criteria:
            review_criteria, _ = public_review_criteria(project)
            has_criteria = review_criteria.exists()
        return ProjectPageObjects(
            course=course,
            project=project,
            description_html=""
            if has_project_guide(project)
            else str(project_page_context.project_description_html(project)),
            shared_lessons=shared_lessons,
            rail_modules=rail_modules,
            module_projects=module_projects,
            family_runs_self_paced=family_runs_self_paced,
            registration_campaign=registration_campaign,
            criteria_url=criteria_url(project) if has_criteria else "",
        )

    # A 404 raises out of ``compute`` and is never cached.
    return _PROJECT_OBJECTS_CACHE.get_or_compute(cache_key, compute)


def project_view(request, course_slug, project_slug, cohort_identifier=None):
    if request.method == "POST":
        return handle_project_post(request, course_slug, project_slug, cohort_identifier)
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

    notice = practice_notice(
        request.user,
        course,
        family_runs_self_paced=objects.family_runs_self_paced,
    )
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
    if context["project_guide_url"]:
        context["attempt_page"] = SUBMIT_PAGE
        context["is_research_project"] = is_mediagen_research_project(project)
        context["has_attempt_criteria"] = (
            context["is_research_project"] or project.criteria_set_operator_managed
        )
    elif project.shared_module is not None:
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
