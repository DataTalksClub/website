from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.http import require_POST

from course_management.observability import record_event
from courses.models.project import PeerReview, Project, ProjectSubmission
from courses.services.enrollment import enroll_learner
from courses.registration_wall import require_registration_approval
from courses.views.url_utils import canonical_cohort_url_kwargs, get_cohort_or_404


def volunteer_review_submission_defaults():
    github_link = (
        "https://github.com/DataTalksClub/course-management-platform"
    )
    defaults = {
        "github_link": github_link,
        "commit_id": "volunteer",
    }
    return defaults


def _project_eval_student_submission(course, project, user):
    student_submission = ProjectSubmission.objects.filter(
        project=project,
        student=user,
        volunteer_review_only=False,
    ).first()

    if student_submission is not None:
        return student_submission

    enrollment, _ = enroll_learner(user, course)
    defaults = volunteer_review_submission_defaults()
    defaults["enrollment"] = enrollment
    student_submission, _ = ProjectSubmission.objects.get_or_create(
        project=project,
        student=user,
        volunteer_review_only=True,
        defaults=defaults,
    )
    return student_submission


def _create_optional_peer_review_if_allowed(
    course,
    project,
    user,
    submission_id,
):
    require_registration_approval(course, user)
    # Validate the target before any write: a missing, cross-project, or
    # self target must leave the learner's enrollment and volunteer
    # submission untouched (audit BE-07).
    submission_under_evaluation = ProjectSubmission.objects.filter(
        id=submission_id,
        project=project,
        volunteer_review_only=False,
    ).first()
    if submission_under_evaluation is None:
        raise Http404("No submission matches the given query.")

    own_submission = ProjectSubmission.objects.filter(
        project=project,
        student=user,
        volunteer_review_only=False,
    ).first()
    if own_submission is not None and own_submission.id == submission_under_evaluation.id:
        return None

    student_submission = _project_eval_student_submission(
        course,
        project,
        user,
    )
    review, created = PeerReview.objects.get_or_create(
        submission_under_evaluation=submission_under_evaluation,
        reviewer=student_submission,
        optional=True,
    )
    return review, created


@login_required
@require_POST
def projects_eval_add(
    request, course_slug, project_slug, submission_id, cohort_identifier=None
):
    course = get_cohort_or_404(course_slug, cohort_identifier)
    project = get_object_or_404(
        Project, course=course, slug=project_slug
    )
    request._resolved_cohort = course  # type: ignore[attr-defined]
    result = _create_optional_peer_review_if_allowed(
        course,
        project,
        request.user,
        submission_id,
    )
    if result is not None:
        review, created = result
        record_event(
            "project.optional_review_added",
            request=request,
            properties={
                "course_slug": course.course.slug,
                "cohort_identifier": course.identifier,
                "project_slug": project.slug,
                "project_id": project.id,
                "review_id": review.id,
                "submission_id": submission_id,
                "created": created,
            },
        )

    response = redirect(
        "cohort_project_list",
        **canonical_cohort_url_kwargs(course),
        project_slug=project.slug,
    )
    return response


@login_required
@require_POST
def projects_eval_delete(
    request,
    course_slug,
    project_slug,
    review_id,
    cohort_identifier=None,
):
    course = get_cohort_or_404(course_slug, cohort_identifier)
    project = get_object_or_404(
        Project, course=course, slug=project_slug
    )
    request._resolved_cohort = course  # type: ignore[attr-defined]

    user = request.user

    student_submission = get_object_or_404(
        ProjectSubmission,
        project=project,
        student=user,
    )

    deleted_count, _ = PeerReview.objects.filter(
        id=review_id,
        reviewer=student_submission,
        optional=True,
    ).delete()
    if deleted_count:
        record_event(
            "project.optional_review_deleted",
            request=request,
            properties={
                "course_slug": course.course.slug,
                "cohort_identifier": course.identifier,
                "project_slug": project_slug,
                "project_id": project.id,
                "review_id": review_id,
            },
        )

    response = redirect(
        "cohort_projects_eval",
        **canonical_cohort_url_kwargs(course),
        project_slug=project_slug,
    )
    return response
