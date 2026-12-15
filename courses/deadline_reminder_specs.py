from courses.deadline_reminder_items import (
    HOMEWORK_REMINDER_COPY,
    PEER_REVIEW_REMINDER_COPY,
    PROJECT_SUBMISSION_REMINDER_COPY,
)
from courses.deadline_reminder_types import ReminderSpec

#: ``item_type`` values, in the order a cohort meets them.
HOMEWORK_ITEM_TYPE = "homework"
PROJECT_ITEM_TYPE = "project"
PEER_REVIEW_ITEM_TYPE = "peer_review"

HOMEWORK_REMINDER_SPEC = ReminderSpec(
    event_kind="homework",
    list_kind="homework",
    item_type=HOMEWORK_ITEM_TYPE,
    # The homework page is where the learner submits.
    route_name="cohort_homework",
    route_slug_kwarg="homework_slug",
    list_name_suffix="deadline reminders",
    copy=HOMEWORK_REMINDER_COPY,
)

PROJECT_SUBMISSION_REMINDER_SPEC = ReminderSpec(
    event_kind="project",
    list_kind="project-submission",
    item_type=PROJECT_ITEM_TYPE,
    # The project page is where the learner submits.
    route_name="cohort_project",
    route_slug_kwarg="project_slug",
    list_name_suffix="submission deadline reminders",
    copy=PROJECT_SUBMISSION_REMINDER_COPY,
)

PEER_REVIEW_REMINDER_SPEC = ReminderSpec(
    event_kind="peer-review",
    list_kind="peer-review",
    item_type=PEER_REVIEW_ITEM_TYPE,
    # The evaluations page lists the learner's assigned reviews.
    route_name="cohort_projects_eval",
    route_slug_kwarg="project_slug",
    list_name_suffix="peer review deadline reminders",
    copy=PEER_REVIEW_REMINDER_COPY,
)
