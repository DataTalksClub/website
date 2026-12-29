"""Allowlisted OpenAPI schemas; never describe or serialize provider secrets."""

from management_auth.constants import MAX_BULK_ITEMS

from .invite_recovery_schemas import invite_recovery_parameters, invite_recovery_schemas
from .join_schemas import member_join_parameters, member_join_schemas
from .models import Application
from .moderator_decisions import MAX_DECLINE_REASON_LENGTH
from .reconciliation_schemas import reconciliation_parameters, reconciliation_schemas
from .services import LINKEDIN_REVIEWABLE_STATUSES

#: The reviewer checklist's author item, worded the same in Studio and the API.
#: The profile URL is optional, so the check is never "the author is the author".
LINKEDIN_AUTHOR_CHECK = (
    "The post's author is the applicant: it matches the claimed profile if one was "
    "given; otherwise check the post author's own profile for LinkedIn verification."
)


def _object(properties, required=None):
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(properties) if required is None else required,
        "properties": properties,
    }


def _reference(name):
    return {"$ref": f"#/components/schemas/{name}"}


def _batch_result(result_fields):
    return _object(
        {
            "results": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_BULK_ITEMS,
                "description": "One outcome per submitted ID, in request order.",
                "items": {
                    "oneOf": [
                        _object(
                            {
                                "application_id": {"type": "string", "format": "uuid"},
                                "result": _object(result_fields),
                            }
                        ),
                        _object(
                            {
                                "application_id": {"type": ["string", "null"], "format": "uuid"},
                                "error": _object(
                                    {
                                        "code": {"type": "string"},
                                        "message": {"type": "string"},
                                    }
                                ),
                            }
                        ),
                    ]
                },
            }
        }
    )


def slack_schemas():
    identifier = {"type": "integer", "minimum": 1}
    nullable_identifier = {"type": ["integer", "null"], "minimum": 1}
    uuid_identifier = {"type": "string", "format": "uuid"}
    nullable_uuid = {"type": ["string", "null"], "format": "uuid"}
    nullable_date = {"type": ["string", "null"], "format": "date-time"}
    summary = {
        "id": uuid_identifier,
        "user_id": identifier,
        "sponsor_id": nullable_uuid,
        "state": {
            "type": "string",
            "enum": ["pending", "approved", "joined", "rejected", "banned"],
        },
        # "course" remains only on historical rows approved before #670.
        "approval_source": {
            "type": "string",
            "enum": [
                "",
                "course",
                "staff",
                "linkedin",
                Application.VOUCH_APPROVAL,
                Application.VOUCH_RENEWAL,
            ],
        },
    }
    slack_id = {"type": "string", "pattern": "^[UW][A-Z0-9]{5,31}$"}
    token = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
    moderator_ref = {"type": "string", "pattern": "^[A-Za-z0-9._:/#-]{1,128}$"}
    slack_state = {"type": "string", "enum": ["active", "deactivated"]}
    branch = {
        "workspace_id": {"type": "string", "maxLength": 32},
        "incident_slack_user_id": slack_id,
        "root_slack_user_id": slack_id,
        "root_relation": {"type": "string", "enum": ["direct_voucher", "incident"]},
        "affected_count": {"type": "integer", "minimum": 1},
        "members": {
            "type": "array",
            "minItems": 1,
            "items": _reference("SlackBranchMember"),
        },
    }
    linkedin_status = {
        "type": "string",
        "enum": ["awaiting", "submitted", "verified", "mismatched"],
    }
    linkedin_issue = {
        "type": "string",
        "enum": ["", "missing", "private", "mismatched", "unverified"],
    }
    checklist = {
        "post_public": {"type": "boolean"},
        "author_is_claimed_profile": {
            "type": "boolean",
            "description": LINKEDIN_AUTHOR_CHECK,
        },
        "profile_identity_verified": {"type": "boolean"},
        "post_matches_template_and_code": {"type": "boolean"},
    }
    application_ids = {
        "type": "array",
        "minItems": 1,
        "maxItems": MAX_BULK_ITEMS,
        "items": uuid_identifier,
    }
    review_result = {"application": _reference("SlackApplicationSummary")}
    linkedin_result = {**review_result, "linkedin_status": linkedin_status, "issue": linkedin_issue}
    linkedin_url = {"type": "string", "maxLength": 500}
    application_code = {"type": "string", "pattern": "^DTC-[2-9A-Z]{6}$"}
    destination = {
        "source": {"type": "string", "enum": ["studio", "environment", "missing", "unreadable"]},
        "rotated_at": nullable_date,
        "rotated_by_id": nullable_identifier,
    }
    return {
        # Write-only: the value is accepted, never described in any response.
        "SlackDestinationRequest": _object(
            {
                "invite_url": {
                    "type": "string",
                    "format": "uri",
                    "maxLength": 2000,
                    "writeOnly": True,
                }
            }
        ),
        "SlackDestinationStatus": _object(destination),
        "SlackDestinationRotateResult": _object({**destination, "replayed": {"type": "boolean"}}),
        "SlackApplicationSummary": _object(summary),
        "SlackApplication": _object(
            {
                **summary,
                "email": {"type": ["string", "null"], "format": "email"},
                "application_code": {"oneOf": [application_code, {"type": "null"}]},
                "bio": {"type": "string", "maxLength": 2000},
                "linkedin": {
                    "oneOf": [{"type": "null"}, _reference("SlackLinkedInEvidence")],
                },
                "heard_from": {"type": "string", "enum": ["", *Application.HeardFrom.values]},
                "heard_from_other": {"type": "string", "maxLength": 255},
                "heard_from_label": {"type": "string"},
            },
            required=[*summary, "email", "application_code", "bio", "linkedin"],
        ),
        "SlackLinkedInEvidence": _object(
            {
                "status": linkedin_status,
                "code": application_code,
                "profile_url": linkedin_url,
                "post_url": linkedin_url,
                "issue": linkedin_issue,
                "submitted_at": nullable_date,
                "reviewed_at": nullable_date,
                "reviewed_by_id": nullable_identifier,
            }
        ),
        "SlackLinkedInReviewRequest": _object(
            {
                "outcome": {"type": "string", "enum": ["verify", "mismatch"]},
                "issue": linkedin_issue,
                # The daily-review SOP; verify needs every item true.
                "checklist": _object(checklist),
                "expected_status": {"type": "string", "enum": list(LINKEDIN_REVIEWABLE_STATUSES)},
            },
            required=["outcome", "expected_status"],
        ),
        "SlackLinkedInReviewResult": _object({**linkedin_result, "replayed": {"type": "boolean"}}),
        "SlackApproveBatchRequest": _object({"application_ids": application_ids}),
        "SlackApproveBatchResult": _batch_result(review_result),
        "SlackLinkedInVerifyBatchRequest": _object(
            {
                "application_ids": application_ids,
                "checklist": _object(
                    {key: {**schema, "const": True} for key, schema in checklist.items()}
                ),
            }
        ),
        "SlackLinkedInVerifyBatchResult": _batch_result(linkedin_result),
        "SlackApplications": _object(
            {
                "applications": {
                    "type": "array",
                    "maxItems": 100,
                    "items": _reference("SlackApplication"),
                },
                "next_after": nullable_identifier,
            }
        ),
        "SlackReviewRequest": _object(
            {
                "action": {"type": "string", "enum": ["approve", "reject"]},
                "expected_state": {"type": "string", "const": "pending"},
                "reason": {
                    "type": "string",
                    "maxLength": MAX_DECLINE_REASON_LENGTH,
                    "description": "Applicant-facing email reason when rejecting a request.",
                },
            },
            required=["action", "expected_state"],
        ),
        "SlackReviewResult": _object({**review_result, "replayed": {"type": "boolean"}}),
        "SlackBranchMember": _object(
            {
                "slack_user_id": slack_id,
                "depth": {"type": "integer", "minimum": 0},
                "invited_by": {**slack_id, "type": ["string", "null"]},
                "edge_source": {
                    "type": ["string", "null"],
                    "enum": ["vouch", "historical_evidence", None],
                },
                "dtc_display_name": {"type": ["string", "null"], "maxLength": 300},
                "slack_state": slack_state,
                "website_banned": {"type": "boolean"},
            }
        ),
        "SlackLineageInviter": _object(
            {
                "slack_user_id": slack_id,
                "edge_source": {"type": "string", "enum": ["vouch", "historical_evidence"]},
            }
        ),
        "SlackLineageApprover": _object(
            {
                "slack_user_id": {**slack_id, "type": ["string", "null"]},
                "classification": {
                    "type": "string",
                    "enum": ["member", "unlinked", "system", "unverified"],
                },
                "approval_source": {"type": "string", "maxLength": 16},
            }
        ),
        "SlackLineage": _object(
            {
                "inviter": {"oneOf": [_reference("SlackLineageInviter"), {"type": "null"}]},
                "approver": {"oneOf": [_reference("SlackLineageApprover"), {"type": "null"}]},
            }
        ),
        "SlackBranchPreview": _object(
            {**branch, "scope_token": token, "lineage": _reference("SlackLineage")}
        ),
        "SlackBranchSuspendRequest": _object(
            {
                "confirmed": {"type": "boolean", "const": True},
                "expected_count": {"type": "integer", "minimum": 1, "maximum": 200000},
                "scope_token": token,
                "moderator_ref": moderator_ref,
            },
            required=["confirmed", "expected_count", "scope_token"],
        ),
        "SlackBranchSuspendResult": _object({**branch, "replayed": {"type": "boolean"}}),
        "SlackStatusRequest": _object(
            {"slack_state": slack_state, "moderator_ref": moderator_ref},
            required=["slack_state"],
        ),
        "SlackStatusResult": _object(
            {
                "workspace_id": {"type": "string", "maxLength": 32},
                "slack_user_id": slack_id,
                "slack_state": slack_state,
                "recorded_at": {"type": "string", "format": "date-time"},
                "changed": {"type": "boolean"},
                "replayed": {"type": "boolean"},
            }
        ),
        "SlackJoinObservation": _object(
            {
                "id": identifier,
                "slack_user_id": {"type": "string", "maxLength": 32},
                "inviter_slack_id": {"type": "string", "maxLength": 32},
                "classification": {
                    "type": "string",
                    "enum": ["website_approved", "outside_flow", "unknown"],
                },
                "application_id": nullable_uuid,
                "sponsor_id": nullable_uuid,
                "observed_at": {"type": "string", "format": "date-time"},
                "joined_at": nullable_date,
            }
        ),
        "SlackJoinReport": _object(
            {
                "joins": {
                    "type": "array",
                    "maxItems": 100,
                    "items": _reference("SlackJoinObservation"),
                },
                "next_after": nullable_identifier,
                "monitor": _object(
                    {"baseline_at": nullable_date, "last_success_at": nullable_date}
                ),
            }
        ),
        **member_join_schemas(),
        **reconciliation_schemas(),
        **invite_recovery_schemas(),
    }


def slack_parameters(key, parameters):
    parameters = reconciliation_parameters(key, member_join_parameters(key, parameters))
    parameters = invite_recovery_parameters(key, parameters)
    if key.startswith("slack."):
        parameters = [
            {**parameter, "schema": {"type": "string", "minLength": 1, "maxLength": 128}}
            if parameter.get("name") == "Idempotency-Key"
            else parameter
            for parameter in parameters
        ]
    if key in {"slack.applications.review", "slack.applications.linkedin_review"}:
        return [
            *parameters,
            {
                "name": "application_id",
                "in": "path",
                "required": True,
                "schema": {"type": "string", "format": "uuid"},
            },
        ]
    if key in {"slack.branches.preview", "slack.branches.suspend", "slack.members.slack_status"}:
        return [
            *parameters,
            {
                "name": "slack_user_id",
                "in": "path",
                "required": True,
                "schema": {"type": "string", "pattern": "^[UW][A-Z0-9]{5,31}$"},
            },
        ]
    if key not in {"slack.applications.list", "slack.joins.report"}:
        return parameters
    selector = "state" if key == "slack.applications.list" else "classification"
    if key == "slack.applications.list":
        parameters = [
            *parameters,
            {
                "name": "attribution_for",
                "in": "query",
                "description": "Include discovery attribution for this application UUID.",
                "schema": {"type": "string", "format": "uuid"},
            },
        ]
    return [
        *parameters,
        {"name": "after", "in": "query", "schema": {"type": "integer", "minimum": 0}},
        {
            "name": "limit",
            "in": "query",
            "schema": {"type": "integer", "minimum": 1, "maximum": 100},
        },
        {"name": selector, "in": "query", "schema": {"type": "string"}},
    ]
