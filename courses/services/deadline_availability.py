"""Learner-facing deadline gates shared by the DTC forms and their writes."""

from datetime import datetime

from community_base.coursework.deadline_policy import deadline_is_managed
from community_base.coursework.deadlines import deadline_is_due, effective_deadline
from django.utils import timezone

from core.page_cache import PAGE_TRANSITION_AT_ATTR
from courses.models.cohort import DeliveryMode
from courses.models.homework import Homework, HomeworkState
from courses.models.project import Project, ProjectState


def homework_accepting_submissions(homework: Homework) -> bool:
    return homework.state == HomeworkState.OPEN.value and _deadline_open(
        homework, homework.due_date
    )


def project_accepting_submissions(project: Project, *, now: datetime | None = None) -> bool:
    return project.state == ProjectState.COLLECTING_SUBMISSIONS.value and _deadline_open(
        project, project.submission_due_date, now
    )


def project_accepting_reviews(project: Project, *, now: datetime | None = None) -> bool:
    return project.state == ProjectState.PEER_REVIEWING.value and _deadline_open(
        project, project.peer_review_due_date, now
    )


def _deadline_open(
    assignment: Homework | Project, deadline: datetime, now: datetime | None = None
) -> bool:
    if not deadline_is_due(deadline, now or timezone.now()):
        return True
    return assignment.course.delivery_mode != DeliveryMode.LIVE


def automatic_close_at(assignment: Homework | Project, deadline: datetime) -> datetime | None:
    """Return a hard close only for assignments covered by the automatic policy."""
    if deadline_is_managed(deadline) and assignment.course.delivery_mode == DeliveryMode.LIVE:
        return effective_deadline(deadline)
    return None


def cap_deadline_cache(request, now: datetime, *instants: datetime | None) -> None:
    """Expire shared HTML before the next change in its submission status."""
    if request is None or request.user.is_authenticated:
        return
    transitions = [instant.timestamp() for instant in instants if instant and now < instant]
    if transitions:
        previous = getattr(request, PAGE_TRANSITION_AT_ATTR, None)
        if previous is not None:
            transitions.append(previous)
        setattr(request, PAGE_TRANSITION_AT_ATTR, min(transitions))


def homework_submission_timing(homework: Homework, *, request=None) -> dict:
    """Describe the actionable date for a homework card, rail or form."""
    now = timezone.now()
    due = homework.due_date
    starts_at = homework.opens_at or homework.starts_at
    if homework.state == HomeworkState.CLOSED.value and starts_at and now < starts_at < due:
        cap_deadline_cache(request, now, starts_at, due)
        return {"state": "upcoming", "at": starts_at}
    if now < due and homework.state == HomeworkState.OPEN.value:
        cap_deadline_cache(request, now, due)
        return {"state": "open", "at": due}

    closes_at = automatic_close_at(homework, due)
    cap_deadline_cache(request, now, closes_at)
    if homework.state == HomeworkState.OPEN.value:
        if closes_at is None:
            return {"state": "open", "at": due}
        if now < closes_at:
            return {"state": "late", "at": closes_at}
    return {"state": "closed", "at": closes_at if closes_at and closes_at <= now else None}


def project_submission_timing(project: Project, *, request=None) -> dict:
    now = timezone.now()
    due = project.submission_due_date
    deadline_passed = due <= now
    closes_at = automatic_close_at(project, due)
    starts_at = project.opens_at or project.starts_at
    upcoming = project.state == ProjectState.CLOSED.value and not deadline_passed
    collecting = project.state == ProjectState.COLLECTING_SUBMISSIONS.value
    closed = closes_at or due
    cap_deadline_cache(request, now, starts_at if upcoming else None, due, closes_at)
    return {
        "deadline_passed": deadline_passed,
        "submissions_not_open_yet": upcoming,
        "submissions_open_at": starts_at if upcoming and starts_at and now < starts_at else None,
        "late_submissions_until": (
            closes_at if collecting and deadline_passed and closes_at and now < closes_at else None
        ),
        "submissions_closed_at": closed
        if closed <= now and (closes_at or not collecting)
        else None,
    }


def project_review_timing(project: Project, *, request=None) -> dict:
    now = timezone.now()
    due = project.peer_review_due_date
    closes_at = automatic_close_at(project, due)
    cap_deadline_cache(request, now, due, closes_at)
    if closes_at and closes_at <= now:
        return {"closed_at": closes_at, "late_until": None}
    return {
        "closed_at": None,
        "late_until": closes_at
        if due <= now and project.state == ProjectState.PEER_REVIEWING.value
        else None,
    }
