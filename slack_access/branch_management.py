"""Authorized branch preview, website suspension and Slack outcome recording.

Shared by the Studio HTML and bearer admin API adapters (Moderator uses the API).
Responses carry Slack member IDs, graph relationships, account state and the DTC
display name only; never email addresses, questionnaire answers or provider data.
Website-side only: deactivating Slack accounts is the Moderator's job, which reports
each confirmed outcome back through ``record_slack_status``.
"""

import hashlib
import json
import re
import secrets
from typing import Any

from community_base.kernel.services import ServiceContext
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import graph, services
from .management_services import (
    SlackManagementError,
    _actor,
    _audit,
    _command,
    _integer,
    _payload,
)
from .models import Membership, RosterMember
from .slack_api import SLACK_ID

_REFERENCE = re.compile(r"[A-Za-z0-9._:/#-]{1,128}\Z")
STATES = (RosterMember.SlackState.ACTIVE.value, RosterMember.SlackState.DEACTIVATED.value)


def _slack_id(value):
    if not isinstance(value, str) or not SLACK_ID.fullmatch(value):
        raise SlackManagementError(400, "invalid_identifier", "Use a Slack member ID.")
    return value


def _reference(value):
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or not _REFERENCE.fullmatch(value):
        raise SlackManagementError(
            400, "invalid_moderator_ref", "Use an opaque reference of 1 to 128 safe characters."
        )
    return value


def _incident(slack_user_id):
    member = Membership.objects.filter(slack_user_id=slack_user_id).first()
    if member is None:
        raise SlackManagementError(404, "not_found", "The Slack member was not found.")
    return member


def _slack_state(member):
    account = getattr(member, "roster_account", None)
    if account is not None:
        return account.slack_state
    # Without a roster row, presence in the active users.list is the observed state.
    return STATES[0] if member.present else STATES[1]


def _workspace():
    # Moderator contract: always the configured workspace identity.
    return getattr(settings, "SLACK_WORKSPACE_ID", "")


def _display_name(member):
    name = member.user.get_full_name().strip() if member.user_id else ""
    return name or None


def _memberships(slack_ids):
    return {
        row.slack_user_id: row
        for row in Membership.objects.filter(slack_user_id__in=slack_ids).select_related(
            "user", "roster_account"
        )
    }


def _decorate(relations):
    """Add current account facts to stored relationship rows."""
    rows = _memberships([relation["slack_user_id"] for relation in relations])
    return [
        {
            **relation,
            "dtc_display_name": _display_name(rows[relation["slack_user_id"]]),
            "slack_state": _slack_state(rows[relation["slack_user_id"]]),
            "website_banned": rows[relation["slack_user_id"]].banned_at is not None,
        }
        for relation in relations
    ]


def _branch(incident):
    branch = graph.branch(incident)
    rows = {
        row.pk: row
        for row in Membership.objects.filter(pk__in=branch.membership_ids).select_related(
            "user", "roster_account"
        )
    }
    relations: list[dict[str, Any]] = sorted(
        (
            {
                "slack_user_id": rows[node.membership_id].slack_user_id,
                "depth": node.depth,
                "invited_by": rows[node.invited_by_id].slack_user_id
                if node.invited_by_id
                else None,
                "edge_source": node.edge_source,
            }
            for node in branch.members
        ),
        key=lambda relation: (relation["depth"], relation["slack_user_id"]),
    )
    by_slack_id = {row.slack_user_id: row for row in rows.values()}
    # The token binds the confirmation to the exact previewed scope and its state:
    # members, relationships, bans, account bindings, Slack state, and the pending
    # applications the suspension would revoke. No profile data enters it.
    fingerprint = {
        "members": [
            [
                relation["slack_user_id"],
                relation["depth"],
                relation["invited_by"],
                relation["edge_source"],
                row.banned_at.isoformat() if row.banned_at else None,
                row.user_id,
                _slack_state(row),
            ]
            for relation in relations
            for row in (by_slack_id[relation["slack_user_id"]],)
        ],
        "applications": [
            [str(public_id), state, sponsor_id, user_id]
            for public_id, state, sponsor_id, user_id in graph.branch_applications(
                branch.membership_ids
            )
            .distinct()
            .order_by("public_id")
            .values_list("public_id", "state", "sponsor_id", "user_id")
        ],
    }
    token = hashlib.sha256(
        json.dumps(fingerprint, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {
        "workspace_id": _workspace(),
        "incident_slack_user_id": incident.slack_user_id,
        "root_slack_user_id": rows[branch.root_id].slack_user_id,
        "root_relation": branch.root_relation,
        "affected_count": len(relations),
        "scope_token": token,
    }, relations


@transaction.atomic
def branch_preview(payload, *, context: ServiceContext):
    actor = _actor(context, ban=True)
    _payload(payload, {"slack_user_id"})
    slack_user_id = _slack_id(payload.get("slack_user_id"))
    services._lock()
    summary, relations = _branch(_incident(slack_user_id))
    _audit(
        "slack.branches.preview",
        context,
        actor,
        metadata={
            "incident_slack_user_id": slack_user_id,
            "affected_count": summary["affected_count"],
        },
    )
    return {**summary, "members": _decorate(relations)}


def branch_suspend(payload, *, context: ServiceContext):
    actor = _actor(context, ban=True)
    _payload(
        payload,
        {"slack_user_id", "confirmed", "expected_count", "scope_token", "moderator_ref"},
    )
    slack_user_id = _slack_id(payload.get("slack_user_id"))
    expected = _integer(payload.get("expected_count"), maximum=200000)
    moderator_ref = _reference(payload.get("moderator_ref"))
    scope_token = payload.get("scope_token")
    if (
        not isinstance(scope_token, str)
        or len(scope_token) != 64
        or any(char not in "0123456789abcdef" for char in scope_token)
    ):
        raise SlackManagementError(400, "invalid_scope", "Preview the branch before confirming.")
    if payload.get("confirmed") is not True:
        raise SlackManagementError(400, "confirmation_required", "Confirm the previewed branch.")

    @transaction.atomic
    def effect():
        services._lock()
        incident = _incident(slack_user_id)
        summary, relations = _branch(incident)
        if summary["affected_count"] != expected or not secrets.compare_digest(
            summary["scope_token"], scope_token
        ):
            raise SlackManagementError(
                409, "scope_conflict", "The branch changed; preview it again."
            )
        services.ban(actor, incident.pk)
        # Stored for replay and audit: identifiers and relationships only.
        return {
            "workspace_id": summary["workspace_id"],
            "incident_slack_user_id": summary["incident_slack_user_id"],
            "root_slack_user_id": summary["root_slack_user_id"],
            "root_relation": summary["root_relation"],
            "affected_count": summary["affected_count"],
            "moderator_ref": moderator_ref,
            "members": relations,
        }

    result = _command("slack.branches.suspend", payload, context, actor, effect)
    result.pop("moderator_ref", None)
    return {**result, "members": _decorate(result["members"])}


def record_slack_status(payload, *, context: ServiceContext):
    actor = _actor(context, ban=True)
    _payload(payload, {"slack_user_id", "slack_state", "moderator_ref"})
    slack_user_id = _slack_id(payload.get("slack_user_id"))
    state = payload.get("slack_state")
    if not isinstance(state, str) or state not in STATES:
        raise SlackManagementError(400, "invalid_state", "Use active or deactivated.")
    moderator_ref = _reference(payload.get("moderator_ref"))

    @transaction.atomic
    def effect():
        services._lock()
        member = _incident(slack_user_id)
        # services._lock() above already serializes every graph and roster mutation.
        account = RosterMember.objects.filter(membership=member).first()
        changed = account is None or account.slack_state != state
        if account is None:
            workspace = getattr(settings, "SLACK_WORKSPACE_ID", "")
            if not workspace:
                raise SlackManagementError(
                    409, "workspace_unknown", "The Slack workspace is not configured."
                )
            account = RosterMember(
                workspace_id=workspace, slack_user_id=slack_user_id, membership=member
            )
        if changed:
            # Website record of the confirmed Slack outcome; it does not change a ban.
            account.slack_state = state
            account.state_source = "moderator"
            account.state_recorded_at = timezone.now()
            account.moderator_ref = moderator_ref
            account.save()
        return {
            "workspace_id": account.workspace_id,
            "slack_user_id": slack_user_id,
            "slack_state": account.slack_state,
            "recorded_at": account.state_recorded_at.isoformat(),
            "changed": changed,
        }

    return _command("slack.members.slack_status", payload, context, actor, effect)
