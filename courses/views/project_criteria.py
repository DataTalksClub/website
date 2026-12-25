"""The Evaluation criteria page of a cohort's project attempts."""

from community_base.coursework.project_criteria import criteria_summary, totals_label
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_safe

from courses.models.project import (
    Project,
    ReviewCriteriaTypes,
    project_yaml_criteria,
)
from courses.services.attempt_flow import (
    PROJECT_GUIDE_COHORT,
    criteria_url,
    has_project_guide,
    is_mediagen_research_project,
    open_project_for_criteria,
    public_review_criteria,
    read_cohort_projects,
    submit_url,
)
from courses.services.project_description import project_description_html
from courses.views.url_utils import cohort_url, get_cohort_or_404


@require_safe
def project_guide(request, course_slug, cohort_identifier, criteria_only=False):
    if (course_slug, cohort_identifier) != PROJECT_GUIDE_COHORT:
        raise Http404
    course = get_cohort_or_404(course_slug, cohort_identifier)
    attempts = read_cohort_projects(course)
    if not attempts:
        raise Http404
    details = {}
    if criteria_only:
        research = next(
            (attempt for attempt in attempts if is_mediagen_research_project(attempt)), None
        )
        standard = [attempt for attempt in attempts if not is_mediagen_research_project(attempt)]
        standard.sort(key=lambda attempt: attempt.criteria_set_operator_managed)
        criteria = next(
            (criteria for attempt in standard if (criteria := project_yaml_criteria(attempt))), []
        )
        details["project_criteria"] = criteria_summary(criteria) if criteria else None
        details["research_criteria_url"] = criteria_url(research) if research else ""
    else:
        project = next((attempt for attempt in attempts if attempt.description), attempts[0])
        details["project_description_html"] = project_description_html(project)
    request._resolved_cohort = course
    return render(
        request,
        "projects/criteria.html",
        {
            "course": course,
            "course_family": course.course,
            "projects_section": True,
            "is_project_guide": not criteria_only,
            **details,
        },
    )


def _review_criteria_summary(criteria):
    rows = [
        {
            "id": str(criterion.pk),
            "title": criterion.description,
            "type": (
                "checklist"
                if criterion.review_criteria_type == ReviewCriteriaTypes.CHECKBOXES.value
                else "scale"
            ),
            "options": [
                {"text": option["criteria"], "points": option["score"]}
                for option in criterion.options
            ],
        }
        for criterion in criteria
    ]
    if not rows:
        return None

    summary = criteria_summary(rows)
    # In the database rubric, checkboxes are not necessarily bonus points.
    for row in summary["criteria"]:
        if row["type"] == "checklist":
            row["list_intro"] = "Select all that apply"
            row["max_points"] = sum(max(0, option["points"]) for option in row["options"])
    summary["totals_label"] = totals_label(sum(row["max_points"] for row in summary["criteria"]), 0)
    return summary


def project_criteria(request, course_slug, project_slug, cohort_identifier=None):
    """Show the requested attempt's rubric and link to the attempt still open."""
    course = get_cohort_or_404(course_slug, cohort_identifier)
    project = get_object_or_404(
        Project.objects.select_related("course__course", "criteria_set"),
        course=course,
        slug=project_slug,
    )
    research = is_mediagen_research_project(project)
    if research or (has_project_guide(project) and project.criteria_set_operator_managed):
        request._resolved_cohort = course
        return render(
            request,
            "projects/criteria.html",
            {
                "course": course,
                "course_family": course.course,
                "project": project,
                "projects_section": True,
                "is_attempt_criteria": True,
                "is_research_criteria": research,
                "project_criteria": criteria_summary(project_yaml_criteria(project)),
            },
        )
    if has_project_guide(project):
        return redirect(cohort_url(course, "cohort_project_section_criteria"))
    own_criteria = project_yaml_criteria(project)
    cohort_preview = False
    if own_criteria:
        summary = criteria_summary(own_criteria)
    else:
        criteria, cohort_preview = public_review_criteria(project)
        summary = _review_criteria_summary(criteria)
    open_project = open_project_for_criteria(request.user, course) if summary else None
    return render(
        request,
        "projects/criteria.html",
        {
            "course": course,
            "course_family": course.course,
            "project": project,
            "project_url": submit_url(project),
            "project_criteria": summary,
            "uses_review_criteria": not own_criteria,
            "cohort_preview": cohort_preview,
            "open_project": open_project,
            "open_project_url": submit_url(open_project) if open_project else "",
        },
    )
