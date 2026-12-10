"""Registered capabilities for already-member reconciliation (intake 10858875)."""

from dataclasses import replace

from . import reconciliation
from .capabilities import _capability

RECONCILIATION_PREVIEW = _capability(
    "slack.reconciliation.preview",
    "Preview pending Slack requests from members already present in Slack (read-only)",
    reconciliation.preview,
    "studio:slack-reconciliation",
    "reconciliation/already-members",
    "SlackReconciliationPreview",
)
RECONCILIATION_PREVIEW = replace(
    RECONCILIATION_PREVIEW,
    admin_api=replace(RECONCILIATION_PREVIEW.admin_api, paginated=True),
)
RECONCILIATION_APPLY = _capability(
    "slack.reconciliation.apply",
    "Mark exactly the previewed already-member requests as joined, with no mail or approval",
    reconciliation.apply,
    "studio:slack-reconciliation-action",
    "reconciliation/already-members",
    "SlackReconciliationResult",
    command=True,
    request_schema="SlackReconciliationRequest",
    fields=("confirmed", "expected_count", "scope_token"),
)
RECONCILIATION_CAPABILITIES = (RECONCILIATION_PREVIEW, RECONCILIATION_APPLY)
