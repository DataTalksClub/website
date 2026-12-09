from dataclasses import dataclass

from courses.models.cohort import Cohort, Enrollment, User
from courses.models.project import (
    Project,
    ProjectState,
    ProjectSubmission,
)
from courses.registration_wall import registration_wall_blocks_user, registration_wall_context
from courses.services.enrollment_flags import learning_in_public_disabled
from courses.services.project_form_adapter import build_project_submission_form
from courses.services.registration_campaigns import active_campaign_for_cohort


@dataclass(frozen=True)
class ProjectContextUserDetails:
    submission: ProjectSubmission | None
    enrollment: Enrollment | None
    certificate_name: str | None


def project_build_context(request, course: Cohort, project: Project) -> dict:
    user = request.user
    is_authenticated = user.is_authenticated
    accepting_submissions = project_accepting_submissions(project)
    wall_blocked = registration_wall_blocks_user(course, user)
    viewer_rows_loaded = is_authenticated and not wall_blocked
    if viewer_rows_loaded:
        user_details = project_context_user_details(user, course, project)
    else:
        user_details = ProjectContextUserDetails(None, None, None)
    disable_learning_in_public = learning_in_public_disabled(user_details.enrollment)

    return {
        "course": course,
        **registration_wall_context(course, user),
        "registration_campaign": active_campaign_for_cohort(course),
        "course_family": course.course,
        "project": project,
        "submission": user_details.submission,
        "has_submission": user_details.submission is not None,
        "is_authenticated": is_authenticated,
        "disabled": not accepting_submissions or wall_blocked,
        "accepting_submissions": accepting_submissions,
        "certificate_name": user_details.certificate_name,
        "disable_learning_in_public": disable_learning_in_public,
        "project_form": build_project_submission_form(
            project,
            user=user,
            enrollment=user_details.enrollment,
            viewer_rows_loaded=viewer_rows_loaded,
            submission=user_details.submission,
        ),
    }


def project_accepting_submissions(project: Project) -> bool:
    return project.state == ProjectState.COLLECTING_SUBMISSIONS.value


def project_context_user_details(
    user: User,
    course: Cohort,
    project: Project,
) -> ProjectContextUserDetails:
    project_submission = project_context_submission(user, project)
    # A page view never enrolls (and so never writes to the primary): the
    # submit POST creates the enrollment inside its save transaction
    # (``ProjectSubmissionForm._save_enrollment``), like a homework submit.
    enrollment = Enrollment.objects.filter(student=user, course=course).first()
    certificate_name = project_context_certificate_name(user, enrollment)
    return ProjectContextUserDetails(
        submission=project_submission,
        enrollment=enrollment,
        certificate_name=certificate_name,
    )


def project_context_submission(
    user: User,
    project: Project,
) -> ProjectSubmission | None:
    return ProjectSubmission.objects.filter(
        project=project,
        student=user,
        volunteer_review_only=False,
    ).first()


def project_context_certificate_name(
    user: User,
    enrollment: Enrollment | None,
) -> str | None:
    from courses.models.learner_profile import learner_profile_for, profile_field_default

    profile = learner_profile_for(user)
    certificate_name = (
        profile.certificate_name
        if profile is not None
        else profile_field_default("certificate_name")
    )
    if certificate_name:
        return certificate_name
    return enrollment.display_name if enrollment else ""
