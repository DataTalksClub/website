"""One transactional command boundary for Studio, API and CLI."""

import uuid

from django.core.exceptions import ValidationError
from django.db import IntegrityError

from core.audit import AuditWriteContext, record_audit_event
from core.idempotency import execute_idempotent
from courses.models import Announcement, Cohort
from courses.services import launch_announcements as announcements
from courses.services import launch_assignments as assignments
from courses.services import launch_batch as batch
from courses.services import launch_templates as templates
from courses.services.launch_generation import generate
from courses.services.launch_test_send import test_send
from courses.services.launch_timing import owning_cohort, timing_owner, update_timing
from courses.services.launch_validation import LaunchError, load_row

_GLOBAL_ONLY_LAUNCH_ACTIONS = frozenset(
    {
        "template_save",
        "template_publish",
        "template_archive",
        "course_create",
    }
)

WRITE_ACTIONS = {
    "template_save": (
        templates.save_template,
        {
            "id",
            "expected_revision",
            "name",
            "channel",
            "kind",
            "subject",
            "body",
            "offset_minutes",
            "seed_key",
        },
    ),
    "template_publish": (templates.publish_template, {"id", "expected_revision"}),
    "template_archive": (templates.archive_template, {"id", "expected_revision", "archived"}),
    "course_create": (assignments.create_course, {"slug", "title", "version_ids"}),
    "cohort_create": (
        assignments.create_cohort,
        {
            "course_id",
            "slug",
            "identifier",
            "title",
            "description",
            "year",
            "delivery_mode",
            "curriculum_format",
        },
    ),
    "assignment_save": (
        assignments.save_assignment,
        {
            "course_id",
            "cohort_id",
            "version_ids",
            "expected_revision",
            "override_defaults",
            "telegram_destination_key",
            "slack_channel_id",
        },
    ),
    "timing_update": (
        update_timing,
        {"target_kind", "id", "starts_at", "provenance", "expected_revision"},
    ),
    "launch": (
        lambda data: generate(load_row(Cohort, data["cohort_id"], lock=True)),
        {"cohort_id"},
    ),
    "compose": (
        announcements.compose,
        {"cohort_id", "version_id", "target_kind", "target_id", "context"},
    ),
    "compose_fanout": (
        announcements.compose_fanout,
        {"cohort_id", "subject", "body", "image_url"},
    ),
    "announcement_edit": (
        announcements.edit_announcement,
        {"id", "subject", "body", "context", "expected_revision", "image_url"},
    ),
    "approve": (announcements.approve, {"id", "expected_revision"}),
    "cancel": (announcements.cancel, {"id", "expected_revision"}),
}
SEND_ACTIONS = {
    "test_send": (test_send, {"id", "destination", "confirmed"}),
    "schedule": (
        announcements.schedule_announcement,
        {"id", "expected_revision", "scheduled_at", "confirmed"},
    ),
    "send": (announcements.schedule_announcement, {"id", "expected_revision", "confirmed"}),
    "launch_and_schedule": (
        batch.execute_batch,
        {"cohort_id", "confirmed", "preview_token"},
    ),
}


def audited_command(action, callback, payload, context):
    result = callback(payload)
    record_audit_event(
        action=f"courses.launch.{action}",
        target_type="courses.launch",
        target_label="course-launch",
        outcome="succeeded",
        context=AuditWriteContext.from_service_context(context),
        changes={},
        metadata={"action": action},
    )
    return result


def _scope_denied(message: str = "You do not have operator access to this course.") -> LaunchError:
    return LaunchError(message, code="course_scope_denied", status=403)


def _require_course_id_allowed(raw_course_id, allowed_course_ids) -> None:
    try:
        course_uuid = uuid.UUID(str(raw_course_id))
    except (TypeError, ValueError) as error:
        raise _scope_denied() from error
    if course_uuid not in allowed_course_ids:
        raise _scope_denied()


def _require_cohort_id_allowed(raw_cohort_id, allowed_course_ids) -> None:
    cohort = load_row(Cohort, raw_cohort_id)
    if cohort.course_id not in allowed_course_ids:
        raise _scope_denied()


def _enforce_launch_command_scope(action, payload, allowed_course_ids) -> None:
    if allowed_course_ids is None:
        return
    if action in _GLOBAL_ONLY_LAUNCH_ACTIONS:
        raise _scope_denied("This action requires global course operator access.")
    if action == "cohort_create":
        _require_course_id_allowed(payload.get("course_id"), allowed_course_ids)
        return
    if action == "assignment_save":
        if payload.get("cohort_id"):
            _require_cohort_id_allowed(payload["cohort_id"], allowed_course_ids)
        elif payload.get("course_id"):
            _require_course_id_allowed(payload["course_id"], allowed_course_ids)
        else:
            raise _scope_denied()
        return
    if action == "timing_update":
        kind = payload.get("target_kind")
        row = timing_owner(kind, payload.get("id"))
        cohort = owning_cohort(kind, row)
        if cohort.course_id not in allowed_course_ids:
            raise _scope_denied()
        return
    if action in {"launch", "compose_fanout", "launch_and_schedule"}:
        _require_cohort_id_allowed(payload.get("cohort_id"), allowed_course_ids)
        return
    if action == "compose":
        _require_cohort_id_allowed(payload.get("cohort_id"), allowed_course_ids)
        kind = payload.get("target_kind")
        row = timing_owner(kind, payload.get("target_id"))
        cohort = owning_cohort(kind, row)
        if cohort.course_id not in allowed_course_ids:
            raise _scope_denied()
        return
    if action in {"announcement_edit", "approve", "cancel", "test_send", "schedule", "send"}:
        announcement = load_row(Announcement, payload.get("id"))
        if announcement.cohort.course_id not in allowed_course_ids:
            raise _scope_denied()
        return
    raise _scope_denied()


def execute_launch(payload, context, actions, *, allowed_course_ids=None):
    action = payload.get("action")
    if not isinstance(action, str) or action not in actions:
        raise LaunchError("Choose a supported launch action.")
    callback, allowed = actions[action]
    if set(payload) - allowed - {"action"}:
        raise LaunchError("The command contains unsupported fields.")
    _enforce_launch_command_scope(action, payload, allowed_course_ids)
    if action in SEND_ACTIONS and payload.get("confirmed") is not True:
        raise LaunchError("Review the preview, audience and destination, then explicitly confirm.")

    try:
        result = execute_idempotent(
            scope=f"course-launch:{context.actor_ref}",
            key=context.idempotency_key or "",
            request=payload,
            command=lambda: audited_command(action, callback, payload, context),
        )
    except (KeyError, TypeError, ValidationError, IntegrityError) as error:
        raise LaunchError(
            "Check the command fields and identifiers; no changes were saved."
        ) from error
    return {**result.value, "replayed": result.replayed}


def write_launch(payload, *, context, allowed_course_ids=None):
    return execute_launch(
        payload,
        context,
        WRITE_ACTIONS,
        allowed_course_ids=allowed_course_ids,
    )


def send_launch(payload, *, context, allowed_course_ids=None):
    return execute_launch(
        payload,
        context,
        SEND_ACTIONS,
        allowed_course_ids=allowed_course_ids,
    )
