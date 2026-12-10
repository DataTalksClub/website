from community_base.coursework.stat_display import project_stat_sections
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from core.page_cache import PAGE_DEPENDENCIES_ATTR, PAGE_TTL_CAP_ATTR
from core.seo import PRODUCTION_CANONICAL_HOST
from core.ttl_cache import SharedTTLCache
from courses.assignment_statistics import (
    calculate_project_statistics,
    stored_or_preview_project_statistics,
)
from courses.models.project import Project, ProjectState, ProjectStatistics
from courses.views.homework_context import _savepoint_scope
from courses.views.url_utils import canonical_cohort_url_kwargs, get_cohort_or_404

#: A completed project's statistics for signed-out visitors (intake 14588913),
#: one entry per project for every worker.  A write to the project, its
#: statistics row or its submissions replaces the generation at once (and the
#: stored anonymous page with it); the TTL only bounds writes that send no signal.
_PROJECT_STATS_CACHE: SharedTTLCache[tuple[int, tuple[str, ...]], ProjectStatistics] = (
    SharedTTLCache(
        "courses.project_stats_page",
        ttl_seconds=3600.0,
        invalidated_by_labels=frozenset(
            {"courses.project", "courses.projectstatistics", "courses.projectsubmission"}
        ),
    )
)


def _anonymous_project_statistics(request, project):
    """Statistics for a signed-out visitor: no write, nothing sent to the primary.

    The rendered page joins the page cache, keyed on this cache's generation,
    so the stored page is served only while the statistics are current.
    """

    try:
        setattr(request, PAGE_DEPENDENCIES_ATTR, _PROJECT_STATS_CACHE.generation_dependency())
    except Exception:  # Unknown freshness: store nothing.
        setattr(request, PAGE_TTL_CAP_ATTR, 0)
    return _PROJECT_STATS_CACHE.get_or_compute(
        (project.pk, _savepoint_scope()),
        lambda: stored_or_preview_project_statistics(project),
    )


def _position(value, minimum, maximum):
    if value is None or minimum is None or maximum is None:
        return None
    if maximum == minimum:
        return 50.0
    return max(0.0, min(100.0, (value - minimum) * 100 / (maximum - minimum)))


def project_statistics_sections(stats):
    """Prepare score ranges for the dashboard-style statistics cards."""
    result = []
    for section in project_stat_sections():
        values = {
            stat_type: stats.get_value(section.field_name, stat_type)
            for stat_type in ("min", "q1", "median", "avg", "q3", "max")
        }
        minimum = values["min"]
        maximum = values["max"]
        has_data = all(value is not None for value in values.values())
        result.append(
            {
                "label": section.label,
                "is_time": section.field_name == "time_spent",
                "values": values,
                "has_data": has_data,
                "q1_position": _position(values["q1"], minimum, maximum),
                "median_position": _position(values["median"], minimum, maximum),
                "average_position": _position(values["avg"], minimum, maximum),
                "q3_position": _position(values["q3"], minimum, maximum),
                "iqr_width": (
                    max(
                        0.0,
                        _position(values["q3"], minimum, maximum)
                        - _position(values["q1"], minimum, maximum),
                    )
                    if has_data
                    else None
                ),
            }
        )
    return result


def incomplete_project_statistics_response(request, course, project):
    messages.error(
        request,
        "This project is not completed yet, so there are no available statistics.",
        extra_tags="project",
    )
    response = redirect(
        "cohort_project",
        **canonical_cohort_url_kwargs(course),
        project_slug=project.slug,
    )
    return response


def project_statistics(request, course_slug, project_slug, cohort_identifier=None):
    course = get_cohort_or_404(course_slug, cohort_identifier)
    project = get_object_or_404(Project, course=course, slug=project_slug)

    if project.state != ProjectState.COMPLETED.value:
        return incomplete_project_statistics_response(
            request,
            course,
            project,
        )

    if request.user.is_authenticated:
        stats = calculate_project_statistics(project, force=False)
    else:
        stats = _anonymous_project_statistics(request, project)

    context = {
        "course": course,
        "course_family": course.course,
        "project": project,
        "stats": stats,
        "stat_sections": project_statistics_sections(stats),
        # Self-canonical on the cohort path; the page stays ``noindex`` (its template).
        "canonical_url": f"https://{PRODUCTION_CANONICAL_HOST}"
        + reverse(
            "cohort_project_statistics",
            kwargs={**canonical_cohort_url_kwargs(course), "project_slug": project.slug},
        ),
    }

    response = render(request, "projects/stats.html", context)
    return response
