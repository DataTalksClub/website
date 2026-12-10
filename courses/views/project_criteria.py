"""The Evaluation criteria page of a cohort's project attempts."""

from community_base.coursework.project_criteria import criteria_summary
from django.shortcuts import get_object_or_404, render

from courses.models.project import Project, project_yaml_criteria
from courses.services.attempt_flow import criteria_page, submit_url
from courses.views.url_utils import get_cohort_or_404


def project_criteria(request, course_slug, project_slug, cohort_identifier=None):
    """The rubric peers score with, plus a pointer to the attempt still open.

    The rubric is the project's own criteria set; only a project without one
    borrows the cohort's.  The cohort lookup skips attempts that are not open
    yet, so reading it alone 404'd a future attempt whose project page links
    here.  A project with no criteria anywhere gets an empty state, not a 404.
    """
    course = get_cohort_or_404(course_slug, cohort_identifier)
    project = get_object_or_404(Project, course=course, slug=project_slug)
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
