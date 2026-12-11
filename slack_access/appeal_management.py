"""Authorized appeal queue and decisions, shared by Studio and the bearer admin API."""

from __future__ import annotations

from typing import Any

from community_base.kernel.services import ServiceContext
from django.core.exceptions import PermissionDenied
from django.db import transaction

from . import appeals, services
from .management_services import (
    SlackManagementError,
    _actor,
    _audit,
    _command,
    _integer,
    _linkedin,
    _page,
    _payload,
)
from .models import JoinFlowAppeal

STATES = tuple(JoinFlowAppeal.State.values)


def _iso(value):
    return value.isoformat() if value else None


def _row(appeal: JoinFlowAppeal) -> dict[str, Any]:
    join = appeal.join
    application = appeal.application
    return {
        "id": appeal.pk,
        "join_id": join.pk,
        "slack_user_id": join.slack_user_id,
        "user_id": join.matched_user_id,
        "joined_at": join.event_time.isoformat(),
        "reason": join.reason,
        "state": appeal.state,
        "route": appeal.route,
        "evidence_route": appeals.evidence_route(appeal)
        if appeal.state == JoinFlowAppeal.State.OPEN
        else appeal.route,
        "suspension": join.suspension,
        "slack_status": join.slack_status,
        "deactivation_confirmed_at": _iso(join.deactivation_confirmed_at),
        "decided_at": _iso(appeal.decided_at),
        "reinstatement_requested_at": _iso(appeal.reinstatement_requested_at),
        "reactivation_confirmed_at": _iso(join.reactivation_confirmed_at),
        "outcome_notified_at": _iso(appeal.outcome_notified_at),
        "application": None
        if application is None
        else {
            "id": str(application.public_id),
            "bio": "",
            "sponsor_id": str(application.sponsor.public_id) if application.sponsor else None,
            "linkedin": _linkedin(application),
        },
    }


def list_appeals(payload, *, context: ServiceContext):
    actor = _actor(context)
    _payload(payload, {"after", "limit", "state"})
    after, limit = _page(payload)
    state = payload.get("state", JoinFlowAppeal.State.OPEN)
    if not isinstance(state, str) or state not in STATES:
        raise SlackManagementError(400, "invalid_state", "Choose open, approved or declined.")
    rows = list(
        JoinFlowAppeal.objects.filter(pk__gt=after, state=state)
        .select_related("join", "application__sponsor", "application__linkedin_evidence")
        .order_by("pk")[: limit + 1]
    )
    _audit("slack.appeals.list", context, actor, metadata={"row_count": min(len(rows), limit)})
    appeals = [_row(row) for row in rows[:limit]]
    # Staff review reads the bio from the profile, never the removed columns.
    from .request_details import review_profiles

    profiles = review_profiles(
        join.matched_user_id
        for join in (row.join for row in rows[:limit])
        if join.matched_user_id is not None
    )
    for row in appeals:
        if row["application"] is not None:
            row["application"]["bio"] = profiles.get(row["user_id"], {}).get("bio", "")
    return {
        "appeals": appeals,
        "next_after": rows[limit - 1].pk if len(rows) > limit else None,
    }


def decide_appeal(payload, *, context: ServiceContext):
    actor = _actor(context)
    _payload(payload, {"appeal_id", "action", "expected_state"})
    appeal_id = _integer(payload.get("appeal_id"))
    action = payload.get("action")
    if (
        not isinstance(action, str)
        or action not in {"approve", "decline"}
        or payload.get("expected_state") != JoinFlowAppeal.State.OPEN
    ):
        raise SlackManagementError(400, "invalid_decision", "Decide an open appeal explicitly.")

    @transaction.atomic
    def effect():
        services._lock()
        current = JoinFlowAppeal.objects.filter(pk=appeal_id).first()
        if current is None:
            raise SlackManagementError(404, "not_found", "The appeal was not found.")
        if current.state != JoinFlowAppeal.State.OPEN:
            raise SlackManagementError(409, "state_conflict", "The appeal was already decided.")
        try:
            appeal = appeals.decide(actor, appeal_id, approve=action == "approve")
        except appeals.AppealUnavailable:
            raise SlackManagementError(
                409, "not_appealable", "This suspension is not an open join-flow appeal."
            ) from None
        except PermissionDenied as error:
            if "evidence" in str(error):
                raise SlackManagementError(
                    409,
                    "evidence_required",
                    "Approval needs a member vouch or verified LinkedIn evidence.",
                ) from None
            raise
        # Replay and audit carry identifiers and states only.
        return {"id": appeal.pk, "state": appeal.state, "route": appeal.route}

    return _command("slack.appeals.decide", payload, context, actor, effect)
