"""DTC's adapter for the shared learner attempt flow (community-base ``attempt_flow``).

Reads one learner's project submissions and peer reviews for a cohort and hands
them to the package, which computes phases, status rows, the attempt sidebar
and the Evaluation criteria page. URLs are this site's cohort project routes.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from community_base.coursework.attempt_flow import (
    OPEN_BADGE,
    attempt_nav_items,
    learner_attempt_phases,
    phase_row,
)
from django.db import connection
from django.db.models import QuerySet
from django.urls import reverse
from django.utils import timezone

from core.ttl_cache import SharedTTLCache
from courses.models.cohort import CurriculumFormat
from courses.models.project import (
    PeerReview,
    PeerReviewState,
    Project,
    ProjectState,
    ProjectSubmission,
    ReviewCriteria,
    criteria_for_project,
    project_yaml_criteria,
)
from courses.views.url_utils import canonical_cohort_url_kwargs, cohort_url

PROJECT_GUIDE_COHORT = ("production-ai-agents-generative-media", "2026")
MEDIAGEN_RESEARCH_ATTEMPTS = frozenset(
    {"research-attempt-0", "research-attempt-1", "research-attempt-2"}
)


def has_projects_section(cohort, *, course_slug: str | None = None) -> bool:
    if cohort.identifier != PROJECT_GUIDE_COHORT[1] or cohort.course_id is None:
        return False
    return (course_slug or cohort.course.slug) == PROJECT_GUIDE_COHORT[0]


def has_project_guide(project: Project) -> bool:
    return has_projects_section(project.course)


def is_mediagen_research_project(project: Project) -> bool:
    return project.slug in MEDIAGEN_RESEARCH_ATTEMPTS and has_project_guide(project)


def project_guide_url(project: Project) -> str:
    return cohort_url(project.course, "cohort_project_guide") if has_project_guide(project) else ""


def _url(name: str, project: Project, **extra) -> str:
    return reverse(
        name,
        kwargs={
            **canonical_cohort_url_kwargs(project.course),
            "project_slug": project.slug,
            **extra,
        },
    )


def submit_url(project: Project) -> str:
    return _url("cohort_project", project)


def reviews_url(project: Project) -> str:
    return _url("cohort_projects_eval", project)


def review_url(review: PeerReview) -> str:
    project = review.submission_under_evaluation.project
    return _url("cohort_projects_eval_submit", project, review_id=review.pk)


def feedback_url(project: Project) -> str:
    return _url("cohort_project_results", project)


def criteria_url(project: Project) -> str:
    return _url("cohort_project_criteria", project)


def public_review_criteria(project: Project) -> tuple[QuerySet[ReviewCriteria], bool]:
    """Return display rows and whether they are a cohort preview."""
    criteria = criteria_for_project(project)
    if criteria.exists() or project.course.curriculum_format == CurriculumFormat.LEGACY:
        return criteria, False
    # A cohort preview does not bind criteria to this attempt for peer review.
    return ReviewCriteria.objects.filter(course_id=project.course_id).order_by("id"), True


@dataclass(frozen=True)
class LearnerAttempts:
    projects: list
    submissions: dict
    assigned: dict
    phases: dict


#: Every page with the course rail (module, lesson, homework, project) lists
#: the cohort's attempts; the list is the same for every reader, so it lives
#: in the shared cache and a project, cohort or criteria-set write replaces it.
_COHORT_PROJECTS_CACHE: SharedTTLCache[tuple[int, tuple[str, ...]], list] = SharedTTLCache(
    "courses.cohort_attempt_projects",
    ttl_seconds=300.0,
    invalidated_by_labels=frozenset(
        {"courses.project", "courses.cohort", "courses.course", "cb_coursework.reviewcriteriaset"}
    ),
)


def read_cohort_projects(cohort) -> list:
    """The cohort's attempts learners can see, read now: closed projects are hidden.

    For a caller that caches the list itself (the rail's shared public value,
    ``courses.templatetags.attempt_rail``): going through
    ``cohort_projects`` there added a default-cache round trip to every
    page that built it (intake fa3ac061).
    """

    return list(
        Project.objects.filter(course=cohort)
        .exclude(state=ProjectState.CLOSED.value)
        .select_related("course__course", "criteria_set")
        .order_by("submission_due_date", "pk")
    )


def cohort_projects(cohort):
    """The cohort's attempts learners can see: closed projects are hidden."""

    def compute() -> list:
        return read_cohort_projects(cohort)

    savepoints = getattr(connection, "savepoint_ids", None)
    scope = tuple(savepoints) if savepoints else ()
    return _COHORT_PROJECTS_CACHE.get_or_compute((cohort.pk, scope), compute)


def learner_attempts(user, cohort, projects=None) -> LearnerAttempts:
    projects = cohort_projects(cohort) if projects is None else list(projects)
    submissions: dict[int, Any] = {}
    assigned: dict = defaultdict(list)
    received: dict = defaultdict(list)
    if getattr(user, "is_authenticated", False) and projects:
        from courses.services.learner_state import (
            learner_project_submissions,
            learner_value_active,
        )

        if learner_value_active():
            held = learner_project_submissions(user)
            for project in projects:
                snap = held.get(project.pk)
                if snap is not None and not snap.volunteer_review_only:
                    submissions[project.pk] = snap
        else:
            for submission in ProjectSubmission.objects.filter(
                student=user, project__in=projects, volunteer_review_only=False
            ):
                submissions[submission.project_id] = submission
        for review in (
            PeerReview.objects.filter(reviewer__student=user, reviewer__project__in=projects)
            .select_related("submission_under_evaluation__project__course__course")
            .order_by("optional", "pk")
        ):
            assigned[review.submission_under_evaluation.project_id].append(review)
        if submissions:
            for review in PeerReview.objects.filter(
                submission_under_evaluation_id__in=[s.pk for s in submissions.values()],
                state=PeerReviewState.SUBMITTED.value,
            ):
                received[review.submission_under_evaluation_id].append(review)
    phases = learner_attempt_phases(
        projects,
        submissions=submissions,
        assigned=assigned,
        received=received,
        criteria_for=project_yaml_criteria,
        now=timezone.now(),
        passing_score=projects[0].course.project_passing_score if projects else 0,
    )
    return LearnerAttempts(projects, submissions, dict(assigned), phases)


def attempt_rows(attempts: LearnerAttempts) -> list[dict]:
    """One status row per attempt: title, status label/tone, link, action, date."""
    rows = []
    for project in attempts.projects:
        row = phase_row(
            attempts.phases[project.pk],
            submit_url=submit_url(project),
            reviews_url=reviews_url(project),
            when=project.submission_due_date,
        )
        rows.append({"project": project, "project_url": submit_url(project), **row})
    return rows


def attempt_steps(attempts: LearnerAttempts, project, *, page="", current_review_id=None):
    """The attempt's sidebar sub-steps for ``project``."""
    return attempt_nav_items(
        attempts.phases.get(project.pk),
        has_submission=project.pk in attempts.submissions,
        assigned_reviews=attempts.assigned.get(project.pk, []),
        course_id=project.course_id,
        submit_url=submit_url(project),
        review_url=review_url,
        feedback_url=feedback_url(project),
        page=page,
        current_review_id=current_review_id,
    )


def open_project_for_criteria(user, cohort) -> Project | None:
    attempts = learner_attempts(user, cohort)
    return next(
        (
            project
            for project in attempts.projects
            if attempts.phases[project.pk].badge_key == OPEN_BADGE
        ),
        None,
    )


def project_rail_context(project, *, page: str, current_review_id=None) -> dict:
    """What a project page needs to show its module rail, or nothing when unplaced."""
    from courses.models.shared_curriculum import SharedLesson

    guide_url = project_guide_url(project)
    if guide_url:
        return {
            "project_guide_url": guide_url,
            "attempt_page": page,
            "current_review_id": current_review_id,
        }
    module = project.shared_module
    if module is None:
        return {}
    return {
        "shared_project_module": module,
        "shared_project_module_lessons": list(
            SharedLesson.objects.filter(module=module, published=True).order_by("position", "id")
        ),
        "legacy_workspace": project.course.legacy_workspace,
        "attempt_page": page,
        "current_review_id": current_review_id,
    }
