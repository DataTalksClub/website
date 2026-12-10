from django.core.paginator import Paginator
from django.db.models import Count, Q

from courses.models.project import (
    PeerReviewState,
    ProjectState,
    ProjectSubmission,
)
from courses.views.project_submission_display import (
    ProjectSubmissionsDecorationData,
    apply_project_group_headings,
    decorate_project_submissions,
    sort_project_submissions_for_view,
)
from courses.votes import PROJECT_VOTES_PER_PROJECT

PROJECT_SUBMISSIONS_PAGE_SIZE = 25


def project_submissions_page(request, project, viewer_state, submissions_list=None):
    """Decorate, sort and paginate the assignment's submissions for this viewer.

    ``submissions_list`` is the public row list when the caller already has it
    (the anonymous list page reads it from the shared cache); every viewer
    flag is applied here, per request, on top of it.
    """
    if submissions_list is None:
        submissions_list = project_submission_rows(project)
    decoration_data = ProjectSubmissionsDecorationData(
        submissions_list=submissions_list,
        project=project,
        viewer_state=viewer_state,
    )
    decorate_project_submissions(decoration_data)
    sort_project_submissions_for_view(
        submissions_list,
        project=project,
        viewer_state=viewer_state,
    )

    submissions_page = paginate_project_submissions(request, submissions_list)
    apply_project_group_headings(submissions_page)
    return submissions_page


def projects_list_context(course, project, submissions_page, viewer_state):
    page_range = submissions_page.paginator.get_elided_page_range(
        submissions_page.number, on_each_side=1, on_ends=1
    )

    return {
        "course": course,
        "course_family": course.course,
        "project": project,
        "submissions": submissions_page.object_list,
        "submissions_page": submissions_page,
        "page_range": page_range,
        "is_authenticated": viewer_state.is_authenticated,
        "has_submission": viewer_state.has_submission,
        "voted_submission_ids": viewer_state.voted_submission_ids,
        "project_votes_per_project": PROJECT_VOTES_PER_PROJECT,
        "project_votes_left": viewer_state.project_votes_left,
    }


def paginate_project_submissions(request, submissions):
    paginator = Paginator(submissions, PROJECT_SUBMISSIONS_PAGE_SIZE)
    page_number = request.GET.get("page")
    return paginator.get_page(page_number)


def project_submission_rows(project) -> list:
    """The assignment's public submission rows, before any viewer decoration."""
    return list(_project_submissions_queryset(project))


def _project_submissions_queryset(project):
    submissions = ProjectSubmission.objects.filter(
        project=project,
        volunteer_review_only=False,
    )
    submissions = submissions.select_related("enrollment")
    submissions = submissions.annotate(
        vote_count=Count("votes", distinct=True),
        review_count=Count(
            "reviews_under_evaluation",
            filter=Q(reviews_under_evaluation__state=PeerReviewState.SUBMITTED.value),
            distinct=True,
        ),
    )

    if project.state == ProjectState.COMPLETED.value:
        return submissions.order_by("-project_score")

    return submissions.order_by("-submitted_at")
