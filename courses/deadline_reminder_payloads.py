"""The one Relay payload every deadline reminder path sends, and how it leaves.

Both reminder paths build their batch here: the scheduled worker backend
(``courses.services.deadline_reminders``) and the operator command
(``send_deadline_reminders``). The shipped ``deadline-reminder`` template is
rendered by Relay from the batch ``context`` merged with each member's own
``metadata``, so this module is the single place that decides what a learner
is told: which item, in which course, due when, and the one link that opens
the page where the missing work is done.
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.utils import timezone

from core.mail_context import site_name
from core.mail_required import checked_batch_context
from core.runtime_config import get_bool_setting
from course_management.package_mail import PURPOSE_DEADLINE_REMINDER
from course_management.public_urls import cohort_route_kwargs, public_route_url
from course_management.relay_campaigns import RelayCampaignError, submit_transient_list
from courses.deadline_reminder_members import (
    command_member_key,
    reminder_members,
)
from courses.deadline_reminder_queries import (
    item_is_open,
    pending_homework_enrollments,
    pending_peer_review_submissions,
    pending_project_submission_enrollments,
    pending_review_counts,
    still_missing,
)
from courses.deadline_reminder_specs import PEER_REVIEW_ITEM_TYPE
from courses.deadline_reminder_types import ReminderEvent, ReminderItemData
from courses.models.homework import Homework

#: The preference category on the Relay side as well as the site's own
#: ``User.email_deadline_reminders``: a contact that opted out of this tag in
#: Relay is skipped there, a learner that opted out on the site is never a
#: member.
REMINDER_CATEGORY_TAG = "deadline-reminders"

#: What became of a reminder batch when it was submitted.
SUBMITTED = "submitted"
#: ``relay.transactional_dry_run`` is on: nothing reached Relay.
DRY_RUN = "dry_run"
#: The item moved, closed or left its phase since the reminder was planned.
CLOSED = "closed"
#: Nobody who was in the batch still misses the action.
EMPTY = "empty"

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReminderSubmission:
    status: str
    members: int
    receipt: dict[str, Any] | None = None


def reminder_event_key(item: ReminderItemData) -> str:
    return f"deadline-reminder:{item.spec.event_kind}:{item.item_id}:{item.reminder_key}"


def reminder_list_key(item: ReminderItemData) -> str:
    return (
        f"deadline-reminders:{item.spec.list_kind}:{item.course.slug}:"
        f"{item.item_slug}:{item.reminder_key}"
    )


def reminder_list_name(item: ReminderItemData) -> str:
    return f"{item.course.title} {item.item_title} {item.reminder_key} {item.spec.list_name_suffix}"


def deadline_action_url(item: ReminderItemData) -> str:
    """The page where the missing work is done: the homework, the project, or
    the evaluations page that lists the learner's assigned reviews."""

    return public_route_url(
        item.spec.route_name,
        cohort_route_kwargs(item.course) | {item.spec.route_slug_kwarg: item.item_slug},
    )


def reminder_context(item: ReminderItemData, action_url: str) -> dict[str, str]:
    """What every member of one reminder batch shares.

    ``course_title`` and ``course_url`` are what the retired generic wording of
    this template read (``course_url`` is the same direct link). They stay in
    the payload so a Relay catalog that still holds that version, because the
    deploy's template mirror failed, renders a valid mail instead of refusing
    every reminder.
    """

    return {
        "course_title": item.course.title,
        "course_url": action_url,
        "item_type": item.spec.item_type,
        "item_title": item.item_title,
        "action_text": item.spec.copy.action_text,
        "action_url": action_url,
    }


def _recipients(item: ReminderItemData) -> tuple[list, dict[int, int] | None]:
    source = item.source
    if isinstance(source, Homework):
        return list(pending_homework_enrollments(source)), None
    if item.spec.item_type == PEER_REVIEW_ITEM_TYPE:
        submissions = list(pending_peer_review_submissions(source))
        counts = pending_review_counts(source, [row.student_id for row in submissions])
        return submissions, counts
    return list(pending_project_submission_enrollments(source)), None


def build_reminder_event(
    item: ReminderItemData,
    *,
    key: str | None = None,
    list_key: str | None = None,
    list_name: str | None = None,
    member_key=command_member_key,
) -> ReminderEvent | None:
    """One reminder batch for ``item``, or ``None`` when nobody misses it.

    ``key`` is Relay's idempotency key for the batch: the same key submitted
    again is a replay that sends nothing twice. The default names the item and
    its reminder window; the scheduled worker passes its checkpoint reference.
    ``member_key`` names each recipient within the batch; the operator command
    keeps the enrollment and submission keys it used before 2026-12-15 (the
    worker names the learner), so a same-key resubmission across the deploy is
    an idempotent replay on Relay.
    """

    recipients, pending_counts = _recipients(item)
    members = reminder_members(
        item,
        recipients,
        pending_counts=pending_counts,
        member_key=member_key,
    )
    if not members:
        return None
    return ReminderEvent(
        key=key or reminder_event_key(item),
        list_key=list_key or reminder_list_key(item),
        list_name=list_name or reminder_list_name(item),
        item=item,
        context=reminder_context(item, deadline_action_url(item)),
        members=members,
    )


def merged_member_context(event: ReminderEvent, member: dict[str, Any]) -> dict[str, Any]:
    """The context Relay renders one member with: the batch context over the
    member's metadata, which is Relay's merge order."""

    return member["metadata"] | event.context


def _rechecked_members(event: ReminderEvent) -> list[dict[str, Any]]:
    """The members who still miss the action, as of right now.

    A learner may submit, turn reminders off or deactivate the account any
    time between the batch being built (queue time for the scheduled worker)
    and this submission. A review count that changed meanwhile is rewritten,
    so the mail never names work the learner already did.
    """

    item = event.item
    user_ids = [member["metadata"]["user_id"] for member in event.members]
    remaining = still_missing(item, user_ids)
    members = []
    for member in event.members:
        metadata = member["metadata"]
        pending = remaining.get(metadata["user_id"])
        if pending is None:
            continue
        if "pending_count" in metadata and metadata["pending_count"] != pending:
            metadata = metadata | {
                "pending_count": pending,
                "intro_text": item.spec.copy.intro_text(
                    item.course.title, item.item_title, pending
                ),
            }
        members.append(member | {"metadata": metadata})
    return members


def submit_reminder_event(
    event: ReminderEvent, *, now: datetime | None = None
) -> ReminderSubmission:
    """Hand one reminder batch to Relay in a single request.

    Checked again right before the request leaves: the item is still open at
    the deadline the reminder names, and every member still misses the action
    and still accepts deadline reminders. While the site's transactional
    dry-run setting is on (``relay.transactional_dry_run``, a database
    override wins over the environment) nothing reaches Relay, as for every
    other site mail. The batch carries the ``deadline-reminders`` category tag
    so a Relay-side opt-out still applies.
    """

    now = now or timezone.now()
    if not item_is_open(event.item, now):
        logger.info("Coursework reminder %s: the item is no longer open.", event.key)
        return ReminderSubmission(CLOSED, 0)
    members = _rechecked_members(event)
    if not members:
        logger.info("Coursework reminder %s: nobody still misses the action.", event.key)
        return ReminderSubmission(EMPTY, 0)
    if get_bool_setting("relay.transactional_dry_run"):
        logger.info(
            "Coursework reminder %s: transactional dry run, %d member(s) not sent.",
            event.key,
            len(members),
        )
        return ReminderSubmission(DRY_RUN, len(members))
    receipt = submit_transient_list(
        list_key=event.list_key,
        name=event.list_name,
        template_key=PURPOSE_DEADLINE_REMINDER,
        idempotency_key=event.key,
        context=checked_batch_context(
            PURPOSE_DEADLINE_REMINDER, event.context | {"site_name": site_name()}, members
        ),
        members=members,
        category=REMINDER_CATEGORY_TAG,
    )
    transient_list = receipt.get("transient_recipient_list")
    if (
        receipt.get("idempotency_key") != event.key
        or receipt.get("template_key") != PURPOSE_DEADLINE_REMINDER
        or not isinstance(transient_list, dict)
        or transient_list.get("key") != event.list_key
        or transient_list.get("member_count") != len(members)
    ):
        raise RelayCampaignError("Relay did not acknowledge the coursework reminder batch.")
    return ReminderSubmission(SUBMITTED, len(members), receipt)
