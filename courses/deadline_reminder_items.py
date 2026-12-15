from courses.deadline_reminder_types import ReminderCopy, ReminderItemData, ReminderSpec
from courses.models.homework import Homework
from courses.models.project import Project


def _homework_intro(course_title: str, item_title: str, pending: int) -> str:
    del pending  # One homework is one thing to submit.
    return f"Please submit {item_title} for {course_title}."


def _project_intro(course_title: str, item_title: str, pending: int) -> str:
    del pending  # One project is one thing to submit.
    return f"Please submit your project for {course_title}: {item_title}."


def _review_intro(course_title: str, item_title: str, pending: int) -> str:
    reviews = "peer review" if pending == 1 else "peer reviews"
    return f"You have {pending} {reviews} left for {item_title} in {course_title}."


def _item_subject(course_title: str, item_title: str, deadline: str) -> str:
    return f"{course_title}: {item_title} is due on {deadline}"


#: The button is short on purpose: the item's title, which can be long, is
#: already in the sentence above it, and a long label does not fit a phone.
HOMEWORK_REMINDER_COPY = ReminderCopy(
    subject=_item_subject,
    intro_text=_homework_intro,
    action_text="Submit homework",
)

PROJECT_SUBMISSION_REMINDER_COPY = ReminderCopy(
    subject=_item_subject,
    intro_text=_project_intro,
    action_text="Submit project",
)

PEER_REVIEW_REMINDER_COPY = ReminderCopy(
    subject=lambda course, title, deadline: (
        f"{course}: peer reviews for {title} are due on {deadline}"
    ),
    intro_text=_review_intro,
    action_text="Complete peer reviews",
)


def homework_reminder_item(
    homework: Homework, spec: ReminderSpec, *, reminder_key: str = "24h"
) -> ReminderItemData:
    return ReminderItemData(
        spec=spec,
        course=homework.course,
        item_slug=homework.slug,
        item_id=homework.pk,
        item_title=homework.title,
        reminder_key=reminder_key,
        deadline=homework.due_date,
        source=homework,
    )


def project_submission_reminder_item(
    project: Project, spec: ReminderSpec, *, reminder_key: str
) -> ReminderItemData:
    return ReminderItemData(
        spec=spec,
        course=project.course,
        item_slug=project.slug,
        item_id=project.pk,
        item_title=project.title,
        reminder_key=reminder_key,
        deadline=project.submission_due_date,
        source=project,
    )


def peer_review_reminder_item(
    project: Project, spec: ReminderSpec, *, reminder_key: str = "24h"
) -> ReminderItemData:
    return ReminderItemData(
        spec=spec,
        course=project.course,
        item_slug=project.slug,
        item_id=project.pk,
        item_title=project.title,
        reminder_key=reminder_key,
        deadline=project.peer_review_due_date,
        source=project,
    )
