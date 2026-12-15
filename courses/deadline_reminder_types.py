from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from courses.models.cohort import Cohort
from courses.models.homework import Homework
from courses.models.project import Project


@dataclass(frozen=True)
class ReminderCopy:
    """The words that differ per kind of coursework.

    ``subject`` and ``intro_text`` receive what the due item knows: its course
    title, its own title, and the deadline in the learner's timezone or the
    count of reviews the learner still has to do. ``action_text`` is the
    button label. One shipped template serves every kind and still names the
    item, the course, the deadline and the one action.
    """

    subject: Callable[[str, str, str], str]
    intro_text: Callable[[str, str, int], str]
    action_text: str


@dataclass(frozen=True)
class ReminderSpec:
    event_kind: str
    list_kind: str
    item_type: str
    route_name: str
    route_slug_kwarg: str
    list_name_suffix: str
    copy: ReminderCopy


@dataclass(frozen=True)
class ReminderWindow:
    key: str
    start: datetime
    end: datetime


@dataclass(frozen=True)
class ReminderItemData:
    """One due item as every recipient of its reminder meets it."""

    spec: ReminderSpec
    course: Cohort
    item_slug: str
    item_id: int
    item_title: str
    reminder_key: str
    deadline: datetime
    source: Homework | Project


@dataclass(frozen=True)
class ReminderEvent:
    """One reminder for one due item: one Relay batch.

    ``context`` is what every member of the batch shares. ``members`` is who
    still misses the action when the batch was built, each with their own
    ``metadata`` (the deadline in their timezone, their greeting, the review
    count). The members are checked once more right before the batch is
    submitted (:func:`courses.deadline_reminder_payloads.submit_reminder_event`).
    """

    key: str
    list_key: str
    list_name: str
    item: ReminderItemData
    context: dict[str, Any]
    members: list[dict[str, Any]]
