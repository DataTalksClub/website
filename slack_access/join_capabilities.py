"""Registered capabilities for the reported-join observation report (#670 W4a)."""

from dataclasses import replace

from . import appeal_management, join_management
from .capabilities import _capability

MEMBER_JOIN_REPORT = _capability(
    "slack.member_joins.report",
    "Compare Dapier-reported Slack joins, their classification and recorded outcomes",
    join_management.member_join_report,
    "studio:slack-member-joins",
    "member-joins",
    "SlackMemberJoinReport",
)
MEMBER_JOIN_REPORT = replace(
    MEMBER_JOIN_REPORT,
    admin_api=replace(
        MEMBER_JOIN_REPORT.admin_api, filter_fields=("classification", "outcome"), paginated=True
    ),
)
MEMBER_JOIN_OUTCOME = _capability(
    "slack.member_joins.outcome",
    "Record the actual outcome of one reported Slack join",
    join_management.record_outcome,
    "studio:slack-member-join-outcome",
    "member-joins/{join_id}/outcome",
    "SlackMemberJoinOutcomeResult",
    command=True,
    request_schema="SlackMemberJoinOutcomeRequest",
    fields=("outcome",),
)
MEMBER_JOIN_MODE = _capability(
    "slack.member_joins.mode",
    "Switch Slack join checks between observe and enforce",
    join_management.set_mode,
    "studio:slack-member-join-mode",
    "member-joins/mode",
    "SlackMemberJoinMode",
    command=True,
    request_schema="SlackMemberJoinModeRequest",
    fields=("mode", "expected_revision"),
    permission=join_management.MODE_PERMISSION,
)
APPEAL_LIST = _capability(
    "slack.appeals.list",
    "Review appeals of join-flow Slack suspensions and their evidence",
    appeal_management.list_appeals,
    "studio:slack-appeals",
    "appeals",
    "SlackAppeals",
)
APPEAL_LIST = replace(
    APPEAL_LIST,
    admin_api=replace(APPEAL_LIST.admin_api, filter_fields=("state",), paginated=True),
)
APPEAL_DECIDE = _capability(
    "slack.appeals.decide",
    "Approve (reinstate in Slack) or decline one join-flow suspension appeal",
    appeal_management.decide_appeal,
    "studio:slack-appeal-decide",
    "appeals/{appeal_id}/decision",
    "SlackAppealDecision",
    command=True,
    request_schema="SlackAppealDecisionRequest",
    fields=("action", "expected_state"),
)
MEMBER_JOIN_CAPABILITIES = (
    MEMBER_JOIN_REPORT,
    MEMBER_JOIN_OUTCOME,
    MEMBER_JOIN_MODE,
    APPEAL_LIST,
    APPEAL_DECIDE,
)
