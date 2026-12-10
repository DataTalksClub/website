"""OpenAPI schemas for already-member reconciliation."""

from .reconciliation import EXCLUSION_REASONS


def _object(properties, required=None):
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(properties) if required is None else required,
        "properties": properties,
    }


def reconciliation_schemas():
    count = {"type": "integer", "minimum": 0}
    nullable_uuid = {"type": ["string", "null"], "format": "uuid"}
    token = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
    excluded = _object({reason: count for reason in EXCLUSION_REASONS})
    return {
        "SlackReconciliationRow": _object(
            {
                "id": {"type": "string", "format": "uuid"},
                "user_id": {"type": "integer", "minimum": 1},
                "slack_user_id": {"type": "string", "maxLength": 32},
                "joined_at": {"type": ["string", "null"], "format": "date-time"},
                "sponsor_id": nullable_uuid,
                "approval_source": {"type": "string", "maxLength": 16},
            }
        ),
        "SlackReconciliationPreview": _object(
            {
                "workspace_id": {"type": "string", "maxLength": 32},
                "eligible_count": count,
                "excluded": excluded,
                "scope_token": token,
                "applications": {
                    "type": "array",
                    "maxItems": 100,
                    "items": {"$ref": "#/components/schemas/SlackReconciliationRow"},
                },
                "next_after": {"type": ["integer", "null"], "minimum": 1},
            }
        ),
        "SlackReconciliationRequest": _object(
            {
                "confirmed": {"type": "boolean", "const": True},
                "expected_count": {"type": "integer", "minimum": 0, "maximum": 200000},
                "scope_token": token,
            }
        ),
        "SlackReconciliationResult": _object(
            {
                "workspace_id": {"type": "string", "maxLength": 32},
                "reconciled_count": count,
                "application_ids": {
                    "type": "array",
                    "items": {"type": "string", "format": "uuid"},
                },
                "excluded": excluded,
                "remaining_eligible": count,
                "replayed": {"type": "boolean"},
            }
        ),
    }


def reconciliation_parameters(key, parameters):
    if key == "slack.reconciliation.preview":
        return [
            *parameters,
            {"name": "after", "in": "query", "schema": {"type": "integer", "minimum": 0}},
            {
                "name": "limit",
                "in": "query",
                "schema": {"type": "integer", "minimum": 1, "maximum": 100},
            },
        ]
    return parameters
