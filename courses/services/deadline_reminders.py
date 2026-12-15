"""DTC's live cohort recipients for the shared coursework reminder schedule.

The package's reminder planner (``community_base.coursework.deadline_reminders``)
queues one intent per due item and checkpoint and calls this backend when the
intent runs. The backend reads who still misses the action at that moment, not
when the intent was queued, and submits one Relay batch per item through
``courses.deadline_reminder_payloads``, which checks once more right before
the request leaves.
"""

from collections.abc import Iterable
from datetime import datetime, timedelta

from community_base.coursework.deadline_reminders import ReminderCheckpoint, ReminderTarget
from community_base.coursework.deadlines import DeadlineStage
from django.utils import timezone

from courses.deadline_reminder_items import (
    homework_reminder_item,
    peer_review_reminder_item,
    project_submission_reminder_item,
)
from courses.deadline_reminder_members import worker_member_key
from courses.deadline_reminder_payloads import build_reminder_event, submit_reminder_event
from courses.deadline_reminder_queries import open_homework, open_projects
from courses.deadline_reminder_specs import (
    HOMEWORK_REMINDER_SPEC,
    PEER_REVIEW_REMINDER_SPEC,
    PROJECT_SUBMISSION_REMINDER_SPEC,
)
from courses.deadline_reminder_types import ReminderItemData, ReminderSpec
from courses.models.homework import Homework
from courses.models.project import Project

_STAGE_SPEC: dict[DeadlineStage, ReminderSpec] = {
    DeadlineStage.HOMEWORK: HOMEWORK_REMINDER_SPEC,
    DeadlineStage.PROJECT_SUBMISSION: PROJECT_SUBMISSION_REMINDER_SPEC,
    DeadlineStage.PROJECT_REVIEW: PEER_REVIEW_REMINDER_SPEC,
}
_STAGE_DUE_FIELD = {
    DeadlineStage.HOMEWORK: "due_date",
    DeadlineStage.PROJECT_SUBMISSION: "submission_due_date",
    DeadlineStage.PROJECT_REVIEW: "peer_review_due_date",
}


def planned_item(
    stage: DeadlineStage,
    target_id: int,
    deadline: datetime,
    checkpoint: ReminderCheckpoint,
    now: datetime,
) -> ReminderItemData | None:
    """The due item as the planner planned it, or ``None`` when it is no longer.

    A deadline that moved, a homework that closed or scored, a project that
    left its phase and a cohort that stopped being live each make the planned
    reminder describe something that is not due, so nothing is sent.
    """

    spec = _STAGE_SPEC[stage]
    reminder_key = checkpoint.value
    due = {"pk": target_id, _STAGE_DUE_FIELD[stage]: deadline}
    if stage == DeadlineStage.HOMEWORK:
        homework: Homework | None = (
            open_homework(now).select_related("course__course").filter(**due).first()
        )
        if homework is None:
            return None
        return homework_reminder_item(homework, spec, reminder_key=reminder_key)
    project: Project | None = (
        open_projects(stage, now).select_related("course__course").filter(**due).first()
    )
    if project is None:
        return None
    if stage == DeadlineStage.PROJECT_SUBMISSION:
        return project_submission_reminder_item(project, spec, reminder_key=reminder_key)
    return peer_review_reminder_item(project, spec, reminder_key=reminder_key)


class ReminderBackend:
    def candidates(self, stage: DeadlineStage, now: datetime) -> Iterable[ReminderTarget]:
        one_day_away = now + timedelta(days=1)
        if stage == DeadlineStage.HOMEWORK:
            return (
                ReminderTarget(target_id, deadline)
                for target_id, deadline in open_homework(now)
                .filter(due_date__lte=one_day_away)
                .values_list("pk", "due_date")
            )
        projects = open_projects(stage, now)
        if stage == DeadlineStage.PROJECT_SUBMISSION:
            return (
                ReminderTarget(target_id, deadline)
                for target_id, deadline in projects.filter(
                    submission_due_date__lte=one_day_away
                ).values_list("pk", "submission_due_date")
            )
        return (
            ReminderTarget(target_id, deadline, opened_at)
            for target_id, deadline, opened_at in projects.values_list(
                "pk", "peer_review_due_date", "peer_review_opened_at"
            )
        )

    def send_reminder(
        self,
        stage: DeadlineStage,
        target_id: int,
        deadline: datetime,
        checkpoint: ReminderCheckpoint,
        reference: str,
    ) -> None:
        now = timezone.now()
        item = planned_item(stage, target_id, deadline, checkpoint, now)
        if item is None:
            return
        event = build_reminder_event(
            item,
            # The planner's reference is the batch's Relay identity: a replay
            # of the same intent submits the same key and sends nothing twice.
            key=reference,
            list_key=reference,
            list_name=(
                f"{item.item_title} {checkpoint.value.replace('_', ' ')} "
                f"{item.spec.list_name_suffix}"
            ),
            # The worker names the learner; the operator command keeps its
            # own enrollment and submission member keys.
            member_key=worker_member_key,
        )
        if event is None:
            return
        submit_reminder_event(event, now=now)
