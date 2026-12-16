"""Project attempts as module rail rows, with sub-steps on the attempt's own pages."""

from community_base.coursework.attempt_flow import SUBMIT_PAGE
from django import template
from django.conf import settings

from core.shared_public_cache import CONTENT_VALUE_TTL_SECONDS, shared_public_value
from courses import coursework_badges
from courses.services.attempt_flow import (
    LearnerAttempts,
    attempt_rows,
    attempt_steps,
    cohort_projects,
    has_project_guide,
    has_projects_section,
    learner_attempts,
    read_cohort_projects,
)

register = template.Library()

# The package's attempt badges in DTC's coursework pill vocabulary.
ATTEMPT_STATUS_PILLS = {
    "open": coursework_badges.YOUR_MOVE,
    "review": coursework_badges.YOUR_MOVE,
    "submitted": coursework_badges.DONE,
    "review_completed": coursework_badges.DONE,
    "passed": coursework_badges.RESULT,
    "scored": coursework_badges.RESULT,
    "failed": coursework_badges.PAST,
    "not_submitted": coursework_badges.PAST,
    "closed": coursework_badges.PAST,
}


def _cohort_projects_for_request(request, cohort) -> list:
    """Return non-closed projects of ``cohort``, cached once per (request, cohort)."""

    cache_map = getattr(request, "_rail_cohort_projects", None) if request is not None else None
    if cache_map is not None and cohort.pk in cache_map:
        return cache_map[cohort.pk]
    if settings.ANONYMOUS_PAGE_CACHE_ENABLED:
        projects = shared_public_value(
            "cohort-projects",
            lambda: read_cohort_projects(cohort),
            parts=(cohort.pk,),
            ttl=CONTENT_VALUE_TTL_SECONDS,
        )
    else:
        # Keep the query budget when the shared page cache is disabled.
        projects = cohort_projects(cohort)
    if request is not None:
        if cache_map is None:
            cache_map = {}
            request._rail_cohort_projects = cache_map  # type: ignore[attr-defined]
        cache_map[cohort.pk] = projects
    return projects


def cohort_attempts_for_request(request, user, cohort) -> LearnerAttempts:
    """Load non-closed projects and learner attempts once per (request, cohort, user)."""
    user_id = getattr(user, "pk", None) if getattr(user, "is_authenticated", False) else None
    key = (cohort.pk, user_id)
    cache_map = getattr(request, "_rail_cohort_attempts", None) if request is not None else None
    if cache_map is not None and key in cache_map:
        return cache_map[key]
    # The cohort's visible projects are public; only the learner's own
    # submissions and reviews are read per request (``learner_attempts``).
    projects = _cohort_projects_for_request(request, cohort)
    attempts = learner_attempts(user, cohort, projects)
    if request is not None:
        if cache_map is None:
            cache_map = {}
            request._rail_cohort_attempts = cache_map  # type: ignore[attr-defined]
        cache_map[key] = attempts
    return attempts


def module_attempts_for_request(
    request,
    user,
    cohort,
    module,
    *,
    unplaced: bool = False,
) -> LearnerAttempts:
    """Load attempts placed in ``module`` (or ``unplaced``), skipping ``PeerReview`` when empty."""

    user_id = getattr(user, "pk", None) if getattr(user, "is_authenticated", False) else None
    full_key = (cohort.pk, user_id)
    full_map = getattr(request, "_rail_cohort_attempts", None) if request is not None else None
    if full_map is not None and full_key in full_map:
        return _filter_attempts(full_map[full_key], module, unplaced=unplaced)

    mod_key = (cohort.pk, user_id, None if unplaced else module.pk, unplaced)
    mod_map = getattr(request, "_rail_module_attempts", None) if request is not None else None
    if mod_map is not None and mod_key in mod_map:
        return mod_map[mod_key]

    projects = _cohort_projects_for_request(request, cohort)
    if unplaced:
        matching = [p for p in projects if p.shared_module_id is None]
    else:
        matching = [p for p in projects if p.shared_module_id == module.pk]
    if not matching:
        attempts = LearnerAttempts(projects=[], submissions={}, assigned={}, phases={})
    else:
        attempts = learner_attempts(user, cohort, matching)
    if request is not None:
        if mod_map is None:
            mod_map = {}
            request._rail_module_attempts = mod_map  # type: ignore[attr-defined]
        mod_map[mod_key] = attempts
    return attempts


def _filter_attempts(attempts: LearnerAttempts, module, *, unplaced: bool) -> LearnerAttempts:
    if unplaced:
        projects = [p for p in attempts.projects if p.shared_module_id is None]
    else:
        projects = [p for p in attempts.projects if p.shared_module_id == module.pk]
    return LearnerAttempts(
        projects=projects,
        submissions=attempts.submissions,
        assigned=attempts.assigned,
        phases=attempts.phases,
    )


@register.inclusion_tag("courses/_rail_attempts.html", takes_context=True)
def rail_attempts(context, module, cohort, unplaced=False, project_section=False):
    """Rail rows for the cohort's attempts placed in ``module``; the open one expands.

    ``unplaced=True`` lists the cohort's attempts no module carries instead,
    for the course rail's foot.  The attempt pages put ``current_project``,
    ``attempt_page`` and ``current_review_id`` in their context; pages that
    are not about an attempt (module, lesson, homework) have none of them.
    """
    current_project = context.get("current_project")
    if not hasattr(current_project, "pk"):
        current_project = None
    page = context.get("attempt_page") or ""
    current_review_id = context.get("current_review_id")
    if cohort is None:
        return {"rows": []}
    request = context.get("request")
    user = getattr(request, "user", None)
    course_family = context.get("course_family")
    if project_section:
        attempts = cohort_attempts_for_request(request, user, cohort)
    elif (course_family and has_projects_section(cohort, course_slug=course_family.slug)) or (
        module is None and not unplaced
    ):
        return {"rows": []}
    else:
        attempts = module_attempts_for_request(request, user, cohort, module, unplaced=unplaced)
    rows = []
    is_authenticated = getattr(user, "is_authenticated", False)
    for row in attempt_rows(attempts):
        project = row["project"]
        is_current = current_project is not None and project.pk == current_project.pk
        steps = (
            attempt_steps(attempts, project, page=page, current_review_id=current_review_id)
            if is_current and is_authenticated
            else ()
        )
        has_guide = has_project_guide(project)
        if has_guide:
            steps = tuple(step for step in steps if step.key != "submit")
            if row["url"] and row["url"] != row["project_url"]:
                row["review_url"] = row["url"]
            row["url"] = row["project_url"]
        rows.append(
            {
                **row,
                "pill": ATTEMPT_STATUS_PILLS.get(row["status_key"], coursework_badges.PAST),
                "show_status": is_authenticated and not (has_guide and row["status_key"] == "open"),
                "has_guide": has_guide,
                "is_current": is_current,
                "link_is_current": is_current and (not has_guide or page == SUBMIT_PAGE),
                "steps": steps,
            }
        )
    return {"rows": rows, "unplaced": unplaced}
