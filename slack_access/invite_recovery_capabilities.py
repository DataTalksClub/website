"""Registered Studio and bearer API capabilities for invite recovery."""

from dataclasses import replace

from . import invite_recovery
from .capabilities import _capability

INVITE_RECOVERY_PREVIEW = _capability(
    "slack.invite_recovery.preview",
    "Preview approved Slack applicants whose DTC invite can be recovered (read-only)",
    invite_recovery.preview,
    "studio:slack-invite-recovery",
    "recovery/invites",
    "SlackInviteRecoveryPreview",
)
INVITE_RECOVERY_PREVIEW = replace(
    INVITE_RECOVERY_PREVIEW,
    admin_api=replace(INVITE_RECOVERY_PREVIEW.admin_api, paginated=True),
)
INVITE_RECOVERY_APPLY = _capability(
    "slack.invite_recovery.apply",
    "Send one fresh account-bound DTC invite to exactly one previewed approved applicant",
    invite_recovery.apply,
    "studio:slack-invite-recovery-apply",
    "recovery/invites",
    "SlackInviteRecoveryResult",
    command=True,
    request_schema="SlackInviteRecoveryRequest",
    fields=("application_id", "confirmed", "scope_token"),
)
INVITE_RECOVERY_CAPABILITIES = (INVITE_RECOVERY_PREVIEW, INVITE_RECOVERY_APPLY)
