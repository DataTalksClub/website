"""The Evaluation criteria page of a cohort's project attempts."""

from community_base.coursework.project_criteria import criteria_summary
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_safe

from courses.models.project import Project, project_yaml_criteria
from courses.services.attempt_flow import (
    PROJECT_GUIDE_ATTEMPTS,
    PROJECT_GUIDE_COHORT,
    criteria_page,
    project_guide_url,
    submit_url,
)
from courses.services.project_description import project_description_html
from courses.views.url_utils import get_cohort_or_404


@require_safe
def project_guide(request, course_slug, cohort_identifier):
    if (course_slug, cohort_identifier) != PROJECT_GUIDE_COHORT:
        raise Http404
    course = get_cohort_or_404(course_slug, cohort_identifier)
    attempts = list(
        Project.objects.filter(course=course, slug__in=PROJECT_GUIDE_ATTEMPTS)
        .select_related("course__course", "criteria_set")
        .order_by("slug")
    )
    if not attempts:
        raise Http404
    project = next((attempt for attempt in attempts if attempt.description), attempts[0])
    criteria = next(
        (criteria for attempt in attempts if (criteria := project_yaml_criteria(attempt))), []
    )
    request._resolved_cohort = course
    return render(
        request,
        "projects/criteria.html",
        {
            "course": course,
            "course_family": course.course,
            "is_project_guide": True,
            "project_description_html": project_description_html(project),
            "project_criteria": criteria_summary(criteria) if criteria else None,
            "project_attempt_links": [(attempt.title, submit_url(attempt)) for attempt in attempts],
        },
    )


def project_criteria(request, course_slug, project_slug, cohort_identifier=None):
    """The rubric peers score with, plus a pointer to the attempt still open.

    The rubric is the project's own criteria set; only a project without one
    borrows the cohort's.  The cohort lookup skips attempts that are not open
    yet, so reading it alone 404'd a future attempt whose project page links
    here.  A project with no criteria anywhere gets an empty state, not a 404.
    """
    course = get_cohort_or_404(course_slug, cohort_identifier)
    project = get_object_or_404(
        Project.objects.select_related("course__course"), course=course, slug=project_slug
    )
    guide_url = project_guide_url(project)
    if guide_url:
        return redirect(guide_url)
    page = criteria_page(request.user, course)
    own_criteria = project_yaml_criteria(project)
    if own_criteria:
        summary = criteria_summary(own_criteria)
    else:
        summary = page["project_criteria"] if page else None
    open_project = page["open_project"] if page else None
    return render(
        request,
        "projects/criteria.html",
        {
            "course": course,
            "course_family": course.course,
            "project": project,
            "project_url": submit_url(project),
            "project_criteria": summary,
            "open_project": open_project,
            "open_project_url": submit_url(open_project) if open_project else "",
        },
    )
