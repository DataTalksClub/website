"""Already-member reconciliation of pending Slack requests (intake 10858875).

A pending request whose applicant is already a present, unbanned, active,
baseline-validated member of the Slack workspace needs neither an approval, a
decline nor an invite: the review API cannot say "already a member" without
falsely declining or approving. This module records exactly that fact.

Effect of a reconciliation, per request: ``state`` becomes ``joined`` and one
``Decision`` row (``already_member``) records who did it. Nothing else changes:
the actual ``joined_at``, ``approval_source``, ``approved_by``/``approved_at``,
the sponsor and every earlier ``Decision`` stay as they were. It sends no mail
and no invite, records no vouch or invitation edge, creates no approval, and
touches neither the roster nor any ban.

Eligibility is re-derived from the database on every call, so a preview and a
confirmation can never disagree about the rules, only about the data (which the
scope token detects).
"""

import hashlib
import json
import secrets
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

from community_base.kernel.services import ServiceContext
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction

from . import services
from .management_services import (
    SlackManagementError,
    _actor,
    _audit,
    _command,
    _integer,
    _page,
    _payload,
)
from .models import (
    Application,
    Decision,
    JoinObservation,
    MemberJoinEvent,
    Membership,
    RosterMember,
)

DECISION_ACTION = "already_member"

#: Why a pending request is left alone. Aggregate counts only ever leave this module.
EXCLUSION_REASONS = (
    "timestamp_only",
    "unmatched",
    "not_present",
    "banned",
    "no_roster",
    "not_baseline",
    "slack_inactive",
    "workspace_mismatch",
    "identity_ineligible",
    "identity_ambiguous",
)


@dataclass(frozen=True)
class Candidate:
    application: Application
    membership: Membership
    roster: RosterMember
    joined_observed_at: object


def _workspace():
    return getattr(settings, "SLACK_WORKSPACE_ID", "")


def _exclusion(application, membership, roster, ambiguous):
    """The first rule a pending request fails, or ``None`` when it is eligible."""

    if membership is None:
        # A joined timestamp without an exactly linked membership proves nothing.
        return "timestamp_only" if application.joined_at else "unmatched"
    if not membership.present:
        return "not_present"
    if membership.banned_at is not None or membership.suspension:
        return "banned"
    if roster is None:
        return "no_roster"
    if roster.slack_state != RosterMember.SlackState.ACTIVE:
        return "slack_inactive"
    if not roster.baseline_validated:
        return "not_baseline"
    workspace = _workspace()
    if (
        not workspace
        or roster.workspace_id != workspace
        or roster.slack_user_id != membership.slack_user_id
    ):
        return "workspace_mismatch"
    if ambiguous:
        return "identity_ambiguous"
    try:
        services._verified(application.user)
    except PermissionDenied:
        return "identity_ineligible"
    return None


def _evaluate(applications: Iterable[Application]):
    """Classify the given pending requests: ``(eligible candidates, exclusion counts)``."""

    rows = list(applications)
    user_ids = [row.user_id for row in rows]
    memberships = {
        member.user_id: member
        for member in Membership.objects.filter(user_id__in=user_ids).select_related(
            "roster_account"
        )
    }
    slack_ids = [member.slack_user_id for member in memberships.values()]
    # One reported join that names another account, or flagged ambiguous, blocks the link.
    ambiguous = {
        (event.slack_user_id, event.workspace_id): event
        for event in MemberJoinEvent.objects.filter(slack_user_id__in=slack_ids)
        if event.identity_ambiguous
    }
    conflicting = {
        (event.slack_user_id, event.workspace_id): event.matched_user_id
        for event in MemberJoinEvent.objects.filter(
            slack_user_id__in=slack_ids, matched_user_id__isnull=False
        )
    }
    observed = {
        row.slack_user_id: row.joined_at
        for row in JoinObservation.objects.filter(slack_user_id__in=slack_ids)
    }
    eligible: list[Candidate] = []
    excluded: Counter = Counter()
    for application in rows:
        membership = memberships.get(application.user_id)
        roster = getattr(membership, "roster_account", None) if membership else None
        key = (membership.slack_user_id, _workspace()) if membership else None
        is_ambiguous = key is not None and (
            key in ambiguous or conflicting.get(key, application.user_id) != application.user_id
        )
        reason = _exclusion(application, membership, roster, is_ambiguous)
        if reason is not None:
            excluded[reason] += 1
            continue
        assert membership is not None and roster is not None
        eligible.append(
            Candidate(application, membership, roster, observed.get(membership.slack_user_id))
        )
    return eligible, excluded


def _scope(*, lock=False):
    queryset = Application.objects.filter(state=Application.State.PENDING).select_related(
        "user", "sponsor"
    )
    if lock:
        queryset = queryset.select_for_update(of=("self",))
    eligible, excluded = _evaluate(queryset.order_by("pk"))
    fingerprint = [
        [
            str(item.application.public_id),
            item.application.user_id,
            item.application.sponsor_id,
            item.application.approval_source,
            item.application.joined_at.isoformat() if item.application.joined_at else None,
            item.membership.pk,
            item.membership.slack_user_id,
            item.roster.pk,
            item.roster.slack_state,
            item.roster.baseline_snapshot_id,
            item.roster.state_recorded_at.isoformat(),
        ]
        for item in eligible
    ]
    token = hashlib.sha256(
        json.dumps(fingerprint, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return eligible, {reason: excluded.get(reason, 0) for reason in EXCLUSION_REASONS}, token


def _row(item: Candidate):
    application = item.application
    return {
        "id": str(application.public_id),
        "user_id": application.user_id,
        "slack_user_id": item.membership.slack_user_id,
        "joined_at": application.joined_at.isoformat() if application.joined_at else None,
        "sponsor_id": str(application.sponsor.public_id) if application.sponsor else None,
        "approval_source": application.approval_source,
    }


def preview(payload, *, context: ServiceContext):
    """Read-only: who would be reconciled, who is left alone and why."""

    actor = _actor(context)
    _payload(payload, {"after", "limit"})
    after, limit = _page(payload)
    eligible, excluded, token = _scope()
    page = [item for item in eligible if item.application.pk > after][: limit + 1]
    _audit(
        "slack.reconciliation.preview",
        context,
        actor,
        metadata={"eligible_count": len(eligible), "excluded": excluded},
    )
    return {
        "workspace_id": _workspace(),
        "eligible_count": len(eligible),
        "excluded": excluded,
        "scope_token": token,
        "applications": [_row(item) for item in page[:limit]],
        "next_after": page[limit - 1].application.pk if len(page) > limit else None,
    }


def apply(payload, *, context: ServiceContext):
    """Reconcile exactly the previewed scope, or refuse when it has changed."""

    actor = _actor(context)
    _payload(payload, {"confirmed", "expected_count", "scope_token"})
    expected = _integer(payload.get("expected_count"), minimum=0, maximum=200000)
    token = payload.get("scope_token")
    if (
        not isinstance(token, str)
        or len(token) != 64
        or any(char not in "0123456789abcdef" for char in token)
    ):
        raise SlackManagementError(400, "invalid_scope", "Preview the requests before confirming.")
    if payload.get("confirmed") is not True:
        raise SlackManagementError(400, "confirmation_required", "Confirm the previewed scope.")

    @transaction.atomic
    def effect():
        services._lock()
        eligible, excluded, current = _scope(lock=True)
        if len(eligible) != expected or not secrets.compare_digest(current, token):
            raise SlackManagementError(
                409, "scope_conflict", "The requests changed; preview them again."
            )
        user = services._actor_user(actor)
        reconciled = []
        for item in eligible:
            application = item.application
            # Only the state flips. A missing joined date is filled from the observed
            # Slack join when one exists, never invented; approval fields are untouched.
            application.state = Application.State.JOINED
            application.redirect_digest = ""
            fields = ["state", "redirect_digest"]
            if application.joined_at is None and item.joined_observed_at is not None:
                application.joined_at = item.joined_observed_at
                fields.append("joined_at")
            application.save(update_fields=fields)
            Decision.objects.create(application=application, actor=user, action=DECISION_ACTION)
            reconciled.append(str(application.public_id))
        # Read back inside the same transaction: nothing eligible is left, and every
        # reconciled request now reads as joined.
        remaining, _, _ = _scope()
        joined = Application.objects.filter(
            public_id__in=reconciled, state=Application.State.JOINED
        ).count()
        if remaining or joined != len(reconciled):
            raise SlackManagementError(
                409, "readback_failed", "The reconciliation could not be verified."
            )
        return {
            "workspace_id": _workspace(),
            "reconciled_count": len(reconciled),
            "application_ids": reconciled,
            "excluded": excluded,
            "remaining_eligible": len(remaining),
        }

    return _command("slack.reconciliation.apply", payload, context, actor, effect)
