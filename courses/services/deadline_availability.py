"""Learner-facing deadline gates shared by the DTC forms and their writes."""

from datetime import datetime

from community_base.coursework.deadlines import deadline_is_due
from django.utils import timezone

from courses.models.cohort import DeliveryMode
from courses.models.homework import Homework, HomeworkState
from courses.models.project import Project, ProjectState


def homework_accepting_submissions(homework: Homework) -> bool:
    return homework.state == HomeworkState.OPEN.value and _deadline_open(
        homework, homework.due_date
    )


def project_accepting_submissions(project: Project) -> bool:
    return project.state == ProjectState.COLLECTING_SUBMISSIONS.value and _deadline_open(
        project, project.submission_due_date
    )


def project_accepting_reviews(project: Project) -> bool:
    return project.state == ProjectState.PEER_REVIEWING.value and _deadline_open(
        project, project.peer_review_due_date
    )


def _deadline_open(assignment: Homework | Project, deadline: datetime) -> bool:
    if not deadline_is_due(deadline, timezone.now()):
        return True
    return assignment.course.delivery_mode != DeliveryMode.LIVE
