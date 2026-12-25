from dataclasses import dataclass

from django.shortcuts import get_object_or_404, render

from courses.models.project import (
    PeerReview,
    PeerReviewState,
    Project,
    ProjectSubmission,
)
from courses.services.project_timeline import ProjectPhase, project_timeline
from courses.views.project_page_context import (
    project_context_submission,
    project_timeline_context,
)
from courses.views.url_utils import get_cohort_or_404


@dataclass(frozen=True)
class ProjectEvalReviewGroups:
    assigned_reviews: list
    selected_reviews: list
    completed_count: int


def split_project_eval_reviews(reviews):
    assigned_reviews = []
    selected_reviews = []
    completed_count = 0

    for review in reviews:
        if review.optional:
            selected_reviews.append(review)
            continue
        assigned_reviews.append(review)
        if review.state == PeerReviewState.SUBMITTED.value:
            completed_count += 1

    return ProjectEvalReviewGroups(
        assigned_reviews=assigned_reviews,
        selected_reviews=selected_reviews,
        completed_count=completed_count,
    )


def student_project_eval_context(course, project, user, eval_closed, eval_not_open=False):
    student_submissions = ProjectSubmission.objects.filter(
        project=project,
        student=user,
    )
    project_submissions = student_submissions.filter(
        volunteer_review_only=False,
    )
    reviews = (
        PeerReview.objects.filter(
            reviewer__in=student_submissions,
            submission_under_evaluation__project=project,
        )
        .select_related(
            "submission_under_evaluation__enrollment",
        )
        .order_by("optional")
    )
    review_groups = split_project_eval_reviews(reviews)
    has_submission = project_submissions.exists()

    return {
        "course": course,
        "course_family": course.course,
        "project": project,
        "reviews": reviews,
        "assigned_reviews": review_groups.assigned_reviews,
        "selected_reviews": review_groups.selected_reviews,
        "is_authenticated": True,
        "number_of_completed_evaluation": review_groups.completed_count,
        "has_submission": has_submission,
        "eval_closed": eval_closed,
        "eval_not_open": eval_not_open,
    }


def projects_eval_view(request, course_slug, project_slug, cohort_identifier=None):
    course = get_cohort_or_404(course_slug, cohort_identifier)
    project = get_object_or_404(Project, course=course, slug=project_slug)
    request._resolved_cohort = course  # type: ignore[attr-defined]

    user = request.user
    is_authenticated = user.is_authenticated
    # The page's three states are the timeline's phases (issue #794): before
    # reviews are assigned, reviewing, and after reviews close.
    timeline = project_timeline(project)
    eval_not_open = timeline.before_review
    eval_closed = not eval_not_open and timeline.phase != ProjectPhase.REVIEWING

    if not is_authenticated:
        context = {
            "course": course,
            "course_family": course.course,
            "project": project,
            "is_authenticated": False,
            "eval_closed": eval_closed,
            "eval_not_open": eval_not_open,
        }
        submission = None
        reviews_done = 0
    else:
        context = student_project_eval_context(
            course,
            project,
            user,
            eval_closed,
            eval_not_open,
        )
        # The learner's own (non-volunteer) submission is needed only to word
        # the timeline; the review counts above already cover the rest.
        submission = (
            project_context_submission(user, project) if context["has_submission"] else None
        )
        reviews_done = context["number_of_completed_evaluation"]
    # The same timeline the project page draws (issue #794): before peer
    # review opens this page says when it will, instead of an undated notice.
    context.update(
        project_timeline_context(
            request,
            course,
            project,
            submission=submission,
            reviews_done=reviews_done,
            timeline=timeline,
        )
    )

    response = render(request, "projects/eval.html", context)
    return response
