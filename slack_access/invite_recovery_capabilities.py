"""Registered capabilities for operator invite recovery (intake f21bf1fc).

The bearer API (and ``dtc slack recover``) is the only runtime adapter; the
Studio side is declared test-only, so no Studio page or navigation entry exists.
"""

from dataclasses import replace

from . import invite_recovery
from .capabilities import _capability


def _api_only(capability):
    return replace(capability, studio=replace(capability.studio, test_only=True))


INVITE_RECOVERY_PREVIEW = _api_only(
    _capability(
        "slack.invite_recovery.preview",
        "Preview approved Slack applicants whose DTC invite can be recovered (read-only)",
        invite_recovery.preview,
        "/studio/slack/recovery/invites",
        "recovery/invites",
        "SlackInviteRecoveryPreview",
    )
)
INVITE_RECOVERY_PREVIEW = replace(
    INVITE_RECOVERY_PREVIEW,
    admin_api=replace(INVITE_RECOVERY_PREVIEW.admin_api, paginated=True),
)
INVITE_RECOVERY_APPLY = _api_only(
    _capability(
        "slack.invite_recovery.apply",
        "Send one fresh account-bound DTC invite to exactly one previewed approved applicant",
        invite_recovery.apply,
        "/studio/slack/recovery/invites/apply",
        "recovery/invites",
        "SlackInviteRecoveryResult",
        command=True,
        request_schema="SlackInviteRecoveryRequest",
        fields=("application_id", "confirmed", "scope_token"),
    )
)
INVITE_RECOVERY_CAPABILITIES = (INVITE_RECOVERY_PREVIEW, INVITE_RECOVERY_APPLY)
