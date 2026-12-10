import logging
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum
from time import time

from community_base.coursework.deadlines import (
    DeadlineStage,
    effective_deadline,
    queue_deadline_followups,
    review_deadline_after_assignment,
)
from django.db import transaction
from django.utils import timezone

from course_management.deadlines import ceil_to_next_hour
from course_management.observability import record_event
from courses.models.project import (
    PeerReview,
    Project,
    ProjectState,
    ProjectSubmission,
    project_has_review_criteria,
)
from courses.project_assignment_selection import (
    select_random_assignment as _select_random_assignment,
)
from courses.services.launch_validation import serialize_rows

logger = logging.getLogger(__name__)

# How long the peer-review window stays open after submissions close.
PEER_REVIEW_WINDOW = timedelta(days=7)
PROJECT_NOT_COLLECTING_SUBMISSIONS_MESSAGE = (
    "Project is not in 'COLLECTING_SUBMISSIONS' state to assign peer reviews."
)
FUTURE_SUBMISSION_DUE_DATE_MESSAGE = (
    "The submission due date is in the future. "
    "Update the due date to assign peer reviews."
)


# A peer review with no criteria cannot be filled in or scored (CMP 0eccff9).
# CMP checks the cohort's ReviewCriteria rows; here criteria may also come
# from the project's criteria set or inline YAML criteria.
NO_REVIEW_CRITERIA_MESSAGE = (
    "Cannot assign peer reviews: this course has no review criteria defined. "
    "Add review criteria before starting peer reviews."
)


class ProjectActionStatus(Enum):
    OK = "OK"
    FAIL = "Warning"


@dataclass(frozen=True)
class PeerReviewAssignmentData:
    project: Project
    submissions: object
    num_evaluations: int
    started_at: float


def _assignment_precondition_failure(
    project: Project,
    submissions_count: int,
    num_evaluations: int,
) -> tuple[ProjectActionStatus, str] | None:
    if project.state != ProjectState.COLLECTING_SUBMISSIONS.value:
        return (
            ProjectActionStatus.FAIL,
            PROJECT_NOT_COLLECTING_SUBMISSIONS_MESSAGE,
        )

    if not project_has_review_criteria(project):
        return (ProjectActionStatus.FAIL, NO_REVIEW_CRITERIA_MESSAGE)

    now = timezone.now()
    if effective_deadline(project.submission_due_date) > now:
        return (
            ProjectActionStatus.FAIL,
            FUTURE_SUBMISSION_DUE_DATE_MESSAGE,
        )

    if submissions_count <= num_evaluations:
        message = (
            f"Not enough submissions to assign {num_evaluations} peer reviews each."
        )
        return (
            ProjectActionStatus.FAIL,
            message,
        )

    return None


def _open_peer_review_window(project: Project, *, preserve_review_deadline: bool) -> None:
    # Manual assignment still starts a fresh seven-day window. Scheduled
    # assignment honors the deadline already published to learners.
    now = timezone.now()
    if preserve_review_deadline:
        published_deadline = project.peer_review_due_date
        project.peer_review_due_date = review_deadline_after_assignment(published_deadline, now)
        if project.peer_review_due_date != published_deadline:
            if project.review_deadline_rescheduled_from is None:
                project.review_deadline_rescheduled_from = published_deadline
    else:
        project.peer_review_due_date = ceil_to_next_hour(now + PEER_REVIEW_WINDOW)
    project.state = ProjectState.PEER_REVIEWING.value
    project.peer_review_opened_at = now
    project.save()


def _peer_review_assignment_data(project: Project) -> PeerReviewAssignmentData:
    submissions = ProjectSubmission.objects.filter(
        project=project
    ).select_related("enrollment")
    started_at = time()
    return PeerReviewAssignmentData(
        project=project,
        submissions=submissions,
        num_evaluations=project.number_of_peers_to_evaluate,
        started_at=started_at,
    )


def _assign_peer_reviews(data: PeerReviewAssignmentData, *, preserve_review_deadline: bool) -> None:
    assignments = _select_random_assignment(
        data.submissions,
        data.num_evaluations,
        seed=42,
    )
    PeerReview.objects.bulk_create(assignments)
    _open_peer_review_window(data.project, preserve_review_deadline=preserve_review_deadline)


def _log_peer_review_assignment(data: PeerReviewAssignmentData) -> None:
    duration = time() - data.started_at
    logger.info(
        f"Peer reviews assigned for project {data.project.id} in {duration:.2f} seconds."
    )


def assign_peer_reviews_for_project(
    project: Project, *, preserve_review_deadline: bool = False, notify: bool = False
) -> tuple[ProjectActionStatus, str]:
    requested_project = project
    with transaction.atomic():
        rows = Project.objects.filter(pk=requested_project.pk)
        serialize_rows(rows)
        project = rows.get()
        data = _peer_review_assignment_data(project)
        submissions_count = data.submissions.count()
        failure = _assignment_precondition_failure(
            project,
            submissions_count,
            data.num_evaluations,
        )
        if failure is not None:
            _, message = failure
            record_event(
                "project.peer_reviews_assignment_failed",
                properties={
                    "course_slug": project.course.slug,
                    "project_slug": project.slug,
                    "project_id": project.id,
                    "submissions_count": submissions_count,
                    "num_evaluations": data.num_evaluations,
                    "reason": message,
                },
            )
            return failure

        _assign_peer_reviews(data, preserve_review_deadline=preserve_review_deadline)
        if notify:
            queue_deadline_followups(DeadlineStage.PROJECT_SUBMISSION, project.pk)
        requested_project.state = project.state
        requested_project.peer_review_due_date = project.peer_review_due_date
        requested_project.peer_review_opened_at = project.peer_review_opened_at
        requested_project.review_deadline_rescheduled_from = (
            project.review_deadline_rescheduled_from
        )
        _log_peer_review_assignment(data)
        assigned_count = PeerReview.objects.filter(
            submission_under_evaluation__project=project,
        ).count()
        record_event(
            "project.peer_reviews_assigned",
            properties={
                "course_slug": project.course.slug,
                "project_slug": project.slug,
                "project_id": project.id,
                "submissions_count": submissions_count,
                "assigned_count": assigned_count,
                "num_evaluations": data.num_evaluations,
                "duration_ms": int((time() - data.started_at) * 1000),
            },
        )

    message = (
        f"Peer reviews assigned for project {project.id} and state updated to "
        "'PEER_REVIEWING'."
    )
    return (
        ProjectActionStatus.OK,
        message,
    )
