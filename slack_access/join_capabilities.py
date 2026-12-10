"""Registered capabilities for the reported-join observation report (#670 W4a)."""

from dataclasses import replace

from . import join_management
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
MEMBER_JOIN_CAPABILITIES = (MEMBER_JOIN_REPORT, MEMBER_JOIN_OUTCOME, MEMBER_JOIN_MODE)
