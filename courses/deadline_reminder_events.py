"""The reminder batches ``send_deadline_reminders`` plans for one run.

The command reads the same due items, the same eligibility and the same
template context as the scheduled worker backend
(``courses.services.deadline_reminders``); only the planning differs. The
command looks one UTC day ahead for homework and peer reviews, and one and
eight days ahead for project submissions.
"""

from collections import OrderedDict

from courses.deadline_reminder_items import (
    homework_reminder_item,
    peer_review_reminder_item,
    project_submission_reminder_item,
)
from courses.deadline_reminder_payloads import build_reminder_event
from courses.deadline_reminder_queries import (
    homework_reminder_queryset,
    matching_reminder_key,
    peer_review_reminder_queryset,
    project_submission_reminder_queryset,
    project_submission_reminder_windows,
)
from courses.deadline_reminder_specs import (
    HOMEWORK_REMINDER_SPEC,
    PEER_REVIEW_REMINDER_SPEC,
    PROJECT_SUBMISSION_REMINDER_SPEC,
)
from courses.deadline_reminder_types import ReminderEvent


def homework_events(now, course_slug: str) -> list[ReminderEvent]:
    spec = HOMEWORK_REMINDER_SPEC
    events = []
    for homework in homework_reminder_queryset(now, course_slug):
        event = build_reminder_event(homework_reminder_item(homework, spec))
        if event is not None:
            events.append(event)
    return events


def project_submission_events(now, course_slug: str) -> list[ReminderEvent]:
    spec = PROJECT_SUBMISSION_REMINDER_SPEC
    windows = project_submission_reminder_windows(now)
    events = []
    projects = project_submission_reminder_queryset(now, windows, course_slug)
    for project in projects:
        reminder_key = matching_reminder_key(project.submission_due_date, windows)
        if reminder_key is None:
            continue
        event = build_reminder_event(
            project_submission_reminder_item(project, spec, reminder_key=reminder_key)
        )
        if event is not None:
            events.append(event)
    return events


def peer_review_events(now, course_slug: str) -> list[ReminderEvent]:
    spec = PEER_REVIEW_REMINDER_SPEC
    events = []
    for project in peer_review_reminder_queryset(now, course_slug):
        event = build_reminder_event(peer_review_reminder_item(project, spec))
        if event is not None:
            events.append(event)
    return events


def build_reminder_events(now, course_slug: str = "") -> list[ReminderEvent]:
    """Every reminder the run has for ``now``, one batch per due item."""

    events: OrderedDict[str, ReminderEvent] = OrderedDict()
    planned = [
        *homework_events(now, course_slug),
        *project_submission_events(now, course_slug),
        *peer_review_events(now, course_slug),
    ]
    for event in planned:
        events[event.key] = event
    return list(events.values())


def reminder_event_member_count(events: list[ReminderEvent]) -> int:
    return sum(len(event.members) for event in events)
