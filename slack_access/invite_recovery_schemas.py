"""OpenAPI schemas for operator invite recovery."""

from .invite_recovery import EXCLUSION_REASONS


def _object(properties, required=None):
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(properties) if required is None else required,
        "properties": properties,
    }


def invite_recovery_schemas():
    count = {"type": "integer", "minimum": 0}
    uuid = {"type": "string", "format": "uuid"}
    nullable_uuid = {"type": ["string", "null"], "format": "uuid"}
    moment = {"type": ["string", "null"], "format": "date-time"}
    token = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
    status = {"type": "string", "enum": ["used", "active", "expired"]}
    source = {"type": "string", "maxLength": 16}
    return {
        "SlackInviteRecoveryRow": _object(
            {
                "id": uuid,
                "user_id": {"type": "integer", "minimum": 1},
                "approval_source": source,
                "sponsor_id": nullable_uuid,
                "approved_at": moment,
                "invite_status": status,
                "invite_issued_at": moment,
                "invite_consumed_at": moment,
                "recovery_count": count,
                "scope_token": token,
            }
        ),
        "SlackInviteRecoveryPreview": _object(
            {
                "destination": _object(
                    {
                        "source": {
                            "type": "string",
                            "enum": ["studio", "environment", "missing", "unreadable"],
                        },
                        "usable": {"type": "boolean"},
                        "rotated_at": moment,
                    }
                ),
                "eligible_count": count,
                "excluded": _object({reason: count for reason in EXCLUSION_REASONS}),
                "applications": {
                    "type": "array",
                    "maxItems": 100,
                    "items": {"$ref": "#/components/schemas/SlackInviteRecoveryRow"},
                },
                "next_after": {"type": ["integer", "null"], "minimum": 1},
                "open_review_request_count": count,
                "open_review_requests": {
                    "type": "array",
                    "maxItems": 100,
                    "items": {"$ref": "#/components/schemas/SlackInviteReviewRequest"},
                },
                "invited_review_request_count": count,
                "invited_review_requests": {
                    "type": "array",
                    "maxItems": 100,
                    "items": {"$ref": "#/components/schemas/SlackInviteReviewRequest"},
                },
            }
        ),
        "SlackInviteReviewRequest": _object(
            {
                "id": uuid,
                "user_id": {"type": "integer", "minimum": 1},
                "email": {"type": "string", "maxLength": 254},
                "requested_at": {"type": "string", "format": "date-time"},
                "invite_consumed_at": {"type": "string", "format": "date-time"},
                "exclusion": {"type": ["string", "null"], "enum": [*EXCLUSION_REASONS, None]},
                "action_reason": {
                    "type": ["string", "null"],
                    "enum": ["dapier_direct_addition", "slack_pending_invitation", None],
                },
            }
        ),
        "SlackInviteRecoveryRequest": _object(
            {
                "application_id": uuid,
                "confirmed": {"type": "boolean", "const": True},
                "scope_token": token,
            }
        ),
        "SlackInviteRecoveryResult": _object(
            {
                "application_id": uuid,
                "approval_source": source,
                "sponsor_id": nullable_uuid,
                "previous_invite_status": status,
                "invite_status": {"type": "string", "const": "active"},
                "invite_issued_at": {"type": "string", "format": "date-time"},
                "invite_expires_at": {"type": "string", "format": "date-time"},
                "delivery_id": uuid,
                "delivery_state": {"type": "string", "maxLength": 32},
                "delivery_key": {"type": "string", "maxLength": 200},
                "replayed": {"type": "boolean"},
            }
        ),
    }


def invite_recovery_parameters(key, parameters):
    if key == "slack.invite_recovery.preview":
        return [
            *parameters,
            {"name": "after", "in": "query", "schema": {"type": "integer", "minimum": 0}},
            {
                "name": "limit",
                "in": "query",
                "schema": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            {
                "name": "application_id",
                "in": "query",
                "schema": {"type": "string", "format": "uuid"},
            },
        ]
    return parameters
