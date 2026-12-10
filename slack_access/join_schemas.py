"""OpenAPI schemas and parameters for the reported-join report, outcomes and mode."""

from .models import JoinFlowAppeal, MemberJoinEvent


def _object(properties, required=None):
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(properties) if required is None else required,
        "properties": properties,
    }


def _enum(values):
    return {"type": "string", "enum": list(values)}


def member_join_schemas():
    nullable_date = {"type": ["string", "null"], "format": "date-time"}
    date = {"type": "string", "format": "date-time"}
    count = {"type": "integer", "minimum": 0}
    outcome = _enum(value for value in MemberJoinEvent.Outcome.values)
    recorded = _enum(value for value in MemberJoinEvent.Outcome.values if value)
    mode = {
        "enforcement_connected": {"type": "boolean"},
        "mode": _enum(["observe", "enforce"]),
        "effective_mode": _enum(["observe", "enforce"]),
        "enforced_since": nullable_date,
        "revision": count,
    }
    return {
        "SlackMemberJoin": _object(
            {
                "id": {"type": "integer", "minimum": 1},
                "event_id": {"type": "string", "maxLength": 128},
                "slack_user_id": {"type": "string", "maxLength": 32},
                "event_time": date,
                "received_at": date,
                "classification": _enum(MemberJoinEvent.Classification.values),
                "reason": {"type": "string", "maxLength": 32},
                "intended_action": _enum(MemberJoinEvent.IntendedAction.values),
                "mode": _enum(["observe", "enforce"]),
                "enforcement": _enum(MemberJoinEvent.Enforcement.values),
                "email_present": {"type": "boolean"},
                "identity_ambiguous": {"type": "boolean"},
                "matched_user_id": {"type": ["integer", "null"], "minimum": 1},
                "application_id": {"type": ["string", "null"], "format": "uuid"},
                "redeliveries": count,
                "outcome": outcome,
                "outcome_recorded_at": nullable_date,
                "moderator_item": {"type": "boolean"},
                "moderator_error": {"type": "string", "maxLength": 32},
                "suspension": _enum(MemberJoinEvent.Suspension.values),
                "slack_status": _enum(["", "active", "deactivated"]),
                "notice": _enum(MemberJoinEvent.Notice.values),
            }
        ),
        "SlackMemberJoinReport": _object(
            {
                "mode": _object(mode),
                "counts": _object(
                    {
                        "classification": {"type": "object", "additionalProperties": count},
                        "intended_action": {"type": "object", "additionalProperties": count},
                        "outcome": {"type": "object", "additionalProperties": count},
                    }
                ),
                "agreement": _object(
                    {
                        key: count
                        for key in (
                            "compared",
                            "agreed",
                            "would_ban_legitimate",
                            "missed_bypass",
                            "review_legitimate",
                            "review_bypass",
                            "unknown",
                            "unrecorded",
                        )
                    }
                ),
                "joins": {
                    "type": "array",
                    "maxItems": 100,
                    "items": {"$ref": "#/components/schemas/SlackMemberJoin"},
                },
                "next_after": {"type": ["integer", "null"], "minimum": 1},
            }
        ),
        "SlackMemberJoinOutcomeRequest": _object({"outcome": recorded}),
        "SlackMemberJoinOutcomeResult": _object(
            {
                "id": {"type": "integer", "minimum": 1},
                "classification": _enum(MemberJoinEvent.Classification.values),
                "intended_action": _enum(MemberJoinEvent.IntendedAction.values),
                "outcome": recorded,
                "outcome_recorded_at": date,
                "replayed": {"type": "boolean"},
            }
        ),
        "SlackMemberJoinModeRequest": _object(
            {"mode": _enum(["observe", "enforce"]), "expected_revision": count}
        ),
        "SlackMemberJoinMode": _object({**mode, "replayed": {"type": "boolean"}}),
        **_appeal_schemas(),
    }


def _appeal_schemas():
    nullable_date = {"type": ["string", "null"], "format": "date-time"}
    text = {"type": "string", "maxLength": 2000}
    route = _enum(["", "vouch", "linkedin"])
    state = _enum(JoinFlowAppeal.State.values)
    linkedin = {
        "type": ["object", "null"],
        "additionalProperties": False,
        "properties": {
            "status": {"type": "string"},
            "code": {"type": "string", "maxLength": 16},
            "profile_url": text,
            "post_url": text,
            "issue": {"type": "string"},
            "submitted_at": nullable_date,
            "reviewed_at": nullable_date,
            "reviewed_by_id": {"type": ["integer", "null"]},
        },
    }
    return {
        "SlackAppeal": _object(
            {
                "id": {"type": "integer", "minimum": 1},
                "join_id": {"type": "integer", "minimum": 1},
                "slack_user_id": {"type": "string", "maxLength": 32},
                "user_id": {"type": ["integer", "null"], "minimum": 1},
                "joined_at": {"type": "string", "format": "date-time"},
                "reason": {"type": "string", "maxLength": 32},
                "state": state,
                "route": route,
                "evidence_route": route,
                "suspension": _enum(MemberJoinEvent.Suspension.values),
                "slack_status": _enum(["", "active", "deactivated"]),
                "deactivation_confirmed_at": nullable_date,
                "decided_at": nullable_date,
                "reinstatement_requested_at": nullable_date,
                "reactivation_confirmed_at": nullable_date,
                "outcome_notified_at": nullable_date,
                "application": {
                    "type": ["object", "null"],
                    "additionalProperties": False,
                    "properties": {
                        "id": {"type": "string", "format": "uuid"},
                        "who": text,
                        "work": text,
                        "what": text,
                        "sponsor_id": {"type": ["string", "null"], "format": "uuid"},
                        "linkedin": linkedin,
                    },
                },
            }
        ),
        "SlackAppeals": _object(
            {
                "appeals": {
                    "type": "array",
                    "maxItems": 100,
                    "items": {"$ref": "#/components/schemas/SlackAppeal"},
                },
                "next_after": {"type": ["integer", "null"], "minimum": 1},
            }
        ),
        "SlackAppealDecisionRequest": _object(
            {"action": _enum(["approve", "decline"]), "expected_state": _enum(["open"])}
        ),
        "SlackAppealDecision": _object(
            {
                "id": {"type": "integer", "minimum": 1},
                "state": state,
                "route": route,
                "replayed": {"type": "boolean"},
            }
        ),
    }


def member_join_parameters(key, parameters):
    if key == "slack.appeals.decide":
        return [
            *parameters,
            {
                "name": "appeal_id",
                "in": "path",
                "required": True,
                "schema": {"type": "integer", "minimum": 1},
            },
        ]
    if key == "slack.appeals.list":
        return [
            *parameters,
            {"name": "after", "in": "query", "schema": {"type": "integer", "minimum": 0}},
            {
                "name": "limit",
                "in": "query",
                "schema": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            {"name": "state", "in": "query", "schema": _enum(JoinFlowAppeal.State.values)},
        ]
    if key == "slack.member_joins.outcome":
        return [
            *parameters,
            {
                "name": "join_id",
                "in": "path",
                "required": True,
                "schema": {"type": "integer", "minimum": 1},
            },
        ]
    if key == "slack.member_joins.report":
        return [
            *parameters,
            {"name": "after", "in": "query", "schema": {"type": "integer", "minimum": 0}},
            {
                "name": "limit",
                "in": "query",
                "schema": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            {
                "name": "classification",
                "in": "query",
                "schema": _enum(MemberJoinEvent.Classification.values),
            },
            {
                "name": "outcome",
                "in": "query",
                "schema": _enum(["unrecorded", *(v for v in MemberJoinEvent.Outcome.values if v)]),
            },
        ]
    return parameters
