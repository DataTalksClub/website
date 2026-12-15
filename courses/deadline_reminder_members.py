"""What each member of a reminder batch carries of their own.

Relay renders every member of a transient list from the batch context merged
with that member's ``metadata``. The batch context names the item, the course
and the action; the metadata holds what differs per learner: the greeting, the
deadline in their own timezone and the words built from it. A key must live on
one side only, because Relay lets the batch context win over a member's value.
"""

from typing import Any

from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from accounts.services.timezones import format_deadline_for_user
from core.mail_context import greeting_name
from course_management.mail_payloads import normalized_user_email
from courses.deadline_reminder_types import ReminderItemData, ReminderSpec
from courses.models.project import ProjectSubmission


def worker_member_key(recipient) -> str:
    """The worker backend's member key: one learner."""

    return f"learner-{recipient.student_id}"


def command_member_key(recipient) -> str:
    """The operator command's member key, as it was before 2026-12-15.

    Relay's per-message key is the batch key plus this, so a batch Relay
    already holds must replay, not send again, when the same key is submitted
    again across the deploy: same batch key, same member keys.
    """

    if isinstance(recipient, ProjectSubmission):
        return f"project-submission:{recipient.pk}"
    return f"enrollment:{recipient.pk}"


def member_metadata(
    spec: ReminderSpec, item: ReminderItemData, user, *, pending: int | None = None
) -> dict[str, Any]:
    """The member's own part of the template context."""

    deadline = format_deadline_for_user(item.deadline, user)["deadline_summary"]
    course_title = item.course.title
    metadata: dict[str, Any] = {
        "user_id": user.pk,
        "user_name": greeting_name(user),
        "deadline": deadline,
        "email_subject": spec.copy.subject(course_title, item.item_title, deadline),
        "intro_text": spec.copy.intro_text(
            course_title, item.item_title, 1 if pending is None else pending
        ),
    }
    if pending is not None:
        metadata["pending_count"] = pending
    return metadata


def learner_member(
    spec: ReminderSpec,
    item: ReminderItemData,
    user,
    *,
    pending: int | None = None,
    source_key: str,
) -> dict[str, Any] | None:
    """One Relay member, or ``None`` for an account that cannot be reached.

    A blank or invalid address is skipped. Duplicates are the caller's to drop
    (``reminder_members``), by address.
    """

    email = normalized_user_email(user)
    if not email:
        return None
    try:
        validate_email(email)
    except ValidationError:
        return None
    return {
        "source_object_key": source_key,
        "email": email,
        "metadata": member_metadata(spec, item, user, pending=pending),
    }


def reminder_members(
    item: ReminderItemData,
    recipients,
    *,
    pending_counts: dict[int, int] | None = None,
    member_key=command_member_key,
) -> list[dict[str, Any]]:
    """One member per reachable learner, once per address.

    With ``pending_counts`` (peer reviews) a learner the count query no longer
    owes a review is left out: they did the work between the two reads. The
    member keys are the caller's identity for each recipient: the worker names
    the learner (``member_key``), the operator command keeps the enrollment and
    submission keys it used before 2026-12-15 so a same-key resubmission
    across the deploy is an idempotent replay on Relay.
    """

    members: list[dict[str, Any]] = []
    seen: set[str] = set()
    for recipient in recipients:
        user = recipient.student
        if pending_counts is not None and user.pk not in pending_counts:
            continue
        member = learner_member(
            item.spec,
            item,
            user,
            pending=None if pending_counts is None else pending_counts.get(user.pk),
            source_key=member_key(recipient),
        )
        if member is None or member["email"] in seen:
            continue
        seen.add(member["email"])
        members.append(member)
    return members
