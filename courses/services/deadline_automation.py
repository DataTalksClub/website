"""DTC's existing grading, enrollment and mail services on the shared runner."""

from collections.abc import Iterable
from datetime import datetime

from community_base.coursework.deadlines import DeadlineAction, DeadlineStage, deadline_is_due
from django.db.models import QuerySet
from django.utils import timezone

from courses.models.certificate import AutomatedCertificateIssue
from courses.models.cohort import DeliveryMode
from courses.models.homework import Homework, HomeworkState
from courses.models.project import Project, ProjectState
from courses.package_notifications import (
    send_homework_score_notification,
    send_peer_review_assignment_notification,
    send_project_score_notification,
)
from courses.project_assignment import ProjectActionStatus, assign_peer_reviews_for_project
from courses.project_scoring import score_project
from courses.scoring import HomeworkScoringStatus, score_homework_submissions
from courses.services.certificates import graduates, issue_certificates
from courses.services.deadline_notices import send_new_certificate_notices
from courses.services.launch_validation import serialize_rows

_PROJECT_WINDOWS = {
    DeadlineStage.PROJECT_SUBMISSION: (
        "submission_due_date",
        ProjectState.COLLECTING_SUBMISSIONS.value,
    ),
    DeadlineStage.PROJECT_REVIEW: ("peer_review_due_date", ProjectState.PEER_REVIEWING.value),
}


def _live_homework() -> QuerySet[Homework]:
    return Homework.objects.filter(
        course__delivery_mode=DeliveryMode.LIVE, state=HomeworkState.OPEN.value
    )


def _live_projects(stage: DeadlineStage) -> QuerySet[Project]:
    _, state = _PROJECT_WINDOWS[stage]
    return Project.objects.filter(course__delivery_mode=DeliveryMode.LIVE, state=state)


def _issue_missing_certificates(project: Project) -> bool:
    cohort = project.course
    if not hasattr(cohort.course, "certificate_template"):
        return False
    # A cohort certificate already prints the last project's submission date.
    # Wait until all of its scheduled project results are settled so earlier
    # attempts cannot issue a certificate dated in the future.
    projects = Project.objects.filter(course=cohort)
    if (
        projects.filter(
            state__in=[
                ProjectState.COLLECTING_SUBMISSIONS.value,
                ProjectState.PEER_REVIEWING.value,
            ],
        ).exists()
        or projects.filter(submission_due_date__gt=timezone.now()).exists()
    ):
        return False

    pending = [
        graduate.enrollment_id for graduate in graduates(cohort) if not graduate.existing_url
    ]
    if pending:
        issue_certificates(cohort, enrollment_ids=pending, automatic_project=project)
    return AutomatedCertificateIssue.objects.filter(project=project).exists()


class DeadlineBackend:
    def candidates(
        self, stage: DeadlineStage, earliest: datetime, cutoff: datetime
    ) -> Iterable[int]:
        if stage == DeadlineStage.HOMEWORK:
            return (
                _live_homework()
                .filter(due_date__range=(earliest, cutoff))
                .order_by("due_date", "pk")
                .values_list("pk", flat=True)
            )
        field, _ = _PROJECT_WINDOWS[stage]
        return (
            _live_projects(stage)
            .filter(**{f"{field}__range": (earliest, cutoff)})
            .order_by(field, "pk")
            .values_list("pk", flat=True)
        )

    def transition(self, stage: DeadlineStage, object_id: int, now: datetime) -> bool:
        if stage == DeadlineStage.HOMEWORK:
            serialize_rows(Homework.objects.filter(pk=object_id))
            homework = _live_homework().filter(pk=object_id).first()
            if homework is None or not deadline_is_due(homework.due_date, now):
                return False
            homework_status, _ = score_homework_submissions(str(homework.pk))
            if homework_status != HomeworkScoringStatus.OK:
                raise RuntimeError("Due homework could not be scored. Check its scoring audit.")
            return True

        field, _ = _PROJECT_WINDOWS[stage]
        serialize_rows(Project.objects.filter(pk=object_id))
        project = _live_projects(stage).filter(pk=object_id).first()
        if project is None or not deadline_is_due(getattr(project, field), now):
            return False
        if stage == DeadlineStage.PROJECT_SUBMISSION:
            if not project.projectsubmission_set.exists():
                project.state = ProjectState.PEER_REVIEWING.value
                project.save(update_fields=["state"])
                return True
            status, _ = assign_peer_reviews_for_project(project, preserve_review_deadline=True)
        else:
            if not project.projectsubmission_set.exists():
                project.state = ProjectState.COMPLETED.value
                project.save(update_fields=["state"])
                return True
            status, _ = score_project(project)
        if status != ProjectActionStatus.OK:
            raise RuntimeError("Due project could not transition. Check its project audit.")
        return True

    def run_action(self, action: DeadlineAction, object_id: int) -> bool | None:
        if action == DeadlineAction.HOMEWORK_RESULTS:
            homework = Homework.objects.filter(
                pk=object_id, state=HomeworkState.SCORED.value
            ).first()
            if homework is not None:
                send_homework_score_notification(homework)
            return None

        project = Project.objects.select_related("course__course").filter(pk=object_id).first()
        if project is None:
            return False
        if action == DeadlineAction.PEER_ASSIGNMENTS:
            if project.state == ProjectState.PEER_REVIEWING.value:
                send_peer_review_assignment_notification(project)
            return None
        if project.state != ProjectState.COMPLETED.value:
            return False
        if action == DeadlineAction.PROJECT_RESULTS:
            send_project_score_notification(project)
        elif action == DeadlineAction.ISSUE_CERTIFICATES:
            return _issue_missing_certificates(project)
        elif action == DeadlineAction.CERTIFICATE_NOTICES:
            send_new_certificate_notices(project)
        return None
