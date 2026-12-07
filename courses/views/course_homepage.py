from django.utils import timezone

from courses.models.cohort import Cohort
from courses.services.curriculum_import import is_derived_cohort_description

ASSIGNMENT_TYPE_ORDER = {
    "homework": 1,
    "project": 2,
    "peer_review": 3,
}


def add_course_homepage_info(
    course: Cohort,
    now,
    *,
    include_assignments: bool = True,
    homeworks=None,
    projects=None,
) -> None:
    today = timezone.localdate(now)

    course.home_outcome = get_course_outcome(course)
    course.home_year = course_year(course)
    course.home_duration_label = course_duration_label(course)
    course.home_registration_open = (
        bool(course.registration_url) and bool(course.start_date) and today < course.start_date
    )
    if include_assignments:
        (
            course.home_current_assignment_label,
            course.home_current_assignment,
        ) = current_assignment_info(course, now, homeworks=homeworks, projects=projects)
    else:
        course.home_current_assignment_label = "Current assignment"
        course.home_current_assignment = None


def get_course_outcome(course: Cohort) -> str:
    family = getattr(course, "course", None)
    # The importer's placeholder cohort description is not copy a lede can
    # show; an authored one still stands ahead of the family's text.
    description = course.description
    if is_derived_cohort_description(description):
        description = ""
    return (
        course.outcome
        or description
        or getattr(family, "outcome", "")
        or getattr(family, "description", "")
        or ""
    )


def course_year(course: Cohort) -> str:
    return str(course.year)


def course_duration_label(course: Cohort) -> str:
    if not course.start_date or not course.end_date:
        return "TBA"

    duration_days = (course.end_date - course.start_date).days + 1
    duration_days = max(duration_days, 1)

    if duration_days >= 14:
        duration_weeks = round(duration_days / 7)
        return f"{duration_weeks} weeks"

    if duration_days == 1:
        return "1 day"

    return f"{duration_days} days"


def current_assignment_info(
    course: Cohort,
    now,
    *,
    homeworks=None,
    projects=None,
) -> tuple[str, dict | None]:
    assignments = get_course_assignments(course, homeworks=homeworks, projects=projects)

    if not assignments:
        return "Current assignment", None

    upcoming_assignments = []
    for assignment in assignments:
        if assignment["due_date"] >= now:
            upcoming_assignments.append(assignment)

    if upcoming_assignments:
        return "Next assignment", upcoming_assignments[0]

    return "Last assignment", assignments[-1]


def get_course_assignments(course: Cohort, *, homeworks=None, projects=None) -> list[dict]:
    assignments = []

    if homeworks is None:
        homeworks = course.homework_set.all()
    for homework in homeworks:
        homework_assignment = homework_assignment_record(homework)
        assignments.append(homework_assignment)

    if projects is None:
        projects = course.project_set.all()
    for project in projects:
        project_assignment = project_assignment_record(project)
        assignments.append(project_assignment)

        peer_review_assignment = peer_review_assignment_record(project)
        assignments.append(peer_review_assignment)

    return sorted(assignments, key=course_assignment_sort_key)


def homework_assignment_record(homework) -> dict:
    return {
        "type": "homework",
        "label": "Homework",
        "title": homework.title,
        "due_date": homework.due_date,
    }


def project_assignment_record(project) -> dict:
    return {
        "type": "project",
        "label": "Project",
        "title": project.title,
        "due_date": project.submission_due_date,
    }


def peer_review_assignment_record(project) -> dict:
    return {
        "type": "peer_review",
        "label": "Peer review",
        "title": project.title,
        "due_date": project.peer_review_due_date,
    }


def course_assignment_sort_key(assignment):
    return (
        assignment["due_date"],
        ASSIGNMENT_TYPE_ORDER[assignment["type"]],
    )
