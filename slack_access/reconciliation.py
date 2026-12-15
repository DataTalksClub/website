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
touches neither the roster nor any ban. The one exception is a request that a
join code approved (the callback's fallback): its seat is deducted as a
confirmed join, atomically with the flip.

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

from allauth.account.models import EmailAddress
from community_base.kernel.services import ServiceContext
from django.conf import settings
from django.db import transaction
from django.db.models import Q

from accounts.identity_resolution import identity_state_eligible
from accounts.identity_values import normalize_account_email

from . import join_codes, services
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


def _pre_identity_exclusion(application, membership, roster, ambiguous):
    """The first membership/roster rule a pending request fails, before identity verification."""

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
    return None


def _verified_user_ids(applications: list[Application]) -> set[int]:
    """Batch-verify active, identity-eligible accounts with a verified primary/matching email."""

    pending_emails: dict[int, str] = {}
    for application in applications:
        user = application.user
        email = normalize_account_email(getattr(user, "email", None))
        if (
            user is not None
            and user.is_active
            and email is not None
            and identity_state_eligible(user)
        ):
            pending_emails[application.user_id] = email
    if not pending_emails:
        return set()
    verified_by_user: dict[int, set[str]] = {}
    for user_id, address in EmailAddress.objects.filter(
        user_id__in=list(pending_emails), verified=True
    ).values_list("user_id", "email"):
        if isinstance(address, str):
            verified_by_user.setdefault(user_id, set()).add(address.casefold())
    return {
        user_id
        for user_id, email in pending_emails.items()
        if email in verified_by_user.get(user_id, ())
    }


def _evaluate(applications: Iterable[Application]):
    """Classify the given pending requests: ``(eligible candidates, exclusion counts)``."""

    rows = list(applications)
    if not rows:
        return [], Counter()
    user_ids = [row.user_id for row in rows]
    memberships = {
        member.user_id: member
        for member in Membership.objects.filter(user_id__in=user_ids).select_related(
            "roster_account"
        )
    }
    slack_ids = [member.slack_user_id for member in memberships.values()]
    ambiguous: set[tuple[str, str]] = set()
    conflicting: dict[tuple[str, str], int] = {}
    observed: dict[str, object] = {}
    if slack_ids:
        # One reported join that names another account, or flagged ambiguous, blocks the link.
        for slack_uid, ws_id, is_ambiguous_flag, matched_uid in (
            MemberJoinEvent.objects.filter(slack_user_id__in=slack_ids)
            .filter(Q(identity_ambiguous=True) | Q(matched_user_id__isnull=False))
            .values_list("slack_user_id", "workspace_id", "identity_ambiguous", "matched_user_id")
        ):
            if is_ambiguous_flag:
                ambiguous.add((slack_uid, ws_id))
            if matched_uid is not None:
                conflicting[(slack_uid, ws_id)] = matched_uid
        observed = dict(
            JoinObservation.objects.filter(slack_user_id__in=slack_ids).values_list(
                "slack_user_id", "joined_at"
            )
        )
    excluded: Counter = Counter()
    survivors: list[tuple[Application, Membership, RosterMember]] = []
    workspace = _workspace()
    for application in rows:
        membership = memberships.get(application.user_id)
        roster = getattr(membership, "roster_account", None) if membership else None
        key = (membership.slack_user_id, workspace) if membership else None
        is_ambiguous = key is not None and (
            key in ambiguous or conflicting.get(key, application.user_id) != application.user_id
        )
        reason = _pre_identity_exclusion(application, membership, roster, is_ambiguous)
        if reason is not None:
            excluded[reason] += 1
            continue
        assert membership is not None and roster is not None
        survivors.append((application, membership, roster))
    verified_ids = _verified_user_ids([application for application, _m, _r in survivors])
    eligible: list[Candidate] = []
    for application, membership, roster in survivors:
        if application.user_id not in verified_ids:
            excluded["identity_ineligible"] += 1
            continue
        eligible.append(
            Candidate(application, membership, roster, observed.get(membership.slack_user_id))
        )
    return eligible, excluded


def _scope():
    queryset = Application.objects.filter(state=Application.State.PENDING).select_related(
        "user__identity", "sponsor"
    )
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
        eligible, excluded, current = _scope()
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
            application.vouch_key = None
            fields = ["state", "redirect_digest", "vouch_key"]
            if application.joined_at is None and item.joined_observed_at is not None:
                application.joined_at = item.joined_observed_at
                fields.append("joined_at")
            application.save(update_fields=fields)
            Decision.objects.create(application=application, actor=user, action=DECISION_ACTION)
            # A genuine roster reconciliation is the join callback's fallback:
            # when the flip finalizes a join-code approval, its seat is
            # deducted here, atomically with the flip (idempotent). Every
            # other route leaves the request with no code and skips this.
            if application.join_code_id is not None:
                join_codes.confirm_code_join(application=application)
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
