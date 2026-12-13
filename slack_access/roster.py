"""Cutover baseline: a complete, private Slack roster snapshot stored only in the database.

The export reuses the read-only ``users.list``/``auth.test`` client and the existing
``SLACK_MONITOR_TOKEN``/``SLACK_WORKSPACE_ID`` access. Rows (workspace, Slack member
ID, active/deactivated, optional DTC account binding) live only in ``RosterMember``;
the run record keeps the capture time, the complete flag and aggregate counts. No
email, name or provider payload is written to a file, a log or a snapshot record.

This is the single way the join monitor gets its baseline: the first complete import
records every active human as a historical join and sets the monitor baseline, so
``poll_joins`` never builds a second one.
"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

from allauth.account.models import EmailAddress
from django.conf import settings
from django.db import transaction
from django.db.models.functions import Upper
from django.utils import timezone

from . import graph
from .models import (
    Application,
    InvitationEdge,
    JoinObservation,
    Membership,
    MonitorState,
    RosterMember,
    RosterSnapshot,
)
from .services import _lock
from .slack_api import ACTIVE, DEACTIVATED, RosterExport, SlackReadClient, SlackReadError


def client_from_settings() -> SlackReadClient:
    return SlackReadClient(
        getattr(settings, "SLACK_MONITOR_TOKEN", ""),
        getattr(settings, "SLACK_WORKSPACE_ID", ""),
    )


_INDEXED_EMAIL_LOOKUP_LIMIT = 200


def verified_identities(emails: Iterable[str]) -> tuple[dict[str, int], set[str]]:
    """Bind an address only to one verified account claimed by one roster account.

    Returns ``(unique, verified)``: casefolded address -> user id for reliable matches,
    and every casefolded verified address (to tell ambiguous from unknown). Resolved in
    memory for large rosters; small ASCII candidate sets use the indexed ``UPPER(email)``
    lookup to avoid scanning every verified address.
    """
    casefolded = [email.casefold() for email in emails if email]
    if not casefolded:
        return {}, set()
    distinct = set(casefolded)
    if len(distinct) <= _INDEXED_EMAIL_LOOKUP_LIMIT and all(email.isascii() for email in distinct):
        rows = (
            EmailAddress.objects.filter(verified=True)
            .annotate(_email_upper=Upper("email"))
            .filter(_email_upper__in=[email.upper() for email in distinct])
            .values_list("email", "user_id")
        )
    else:
        rows = EmailAddress.objects.filter(verified=True).values_list("email", "user_id")
    claims: dict[str, list[int]] = {}
    for email, user_id in rows:
        claims.setdefault(email.casefold(), []).append(user_id)
    unique = {email: user_ids[0] for email, user_ids in claims.items() if len(user_ids) == 1}
    roster_claims = Counter(unique[email] for email in casefolded if email in unique)
    unique = {email: user_id for email, user_id in unique.items() if roster_claims[user_id] == 1}
    return unique, set(claims)


@dataclass(frozen=True)
class _Plan:
    counts: dict[str, int]
    bindings: dict[str, int | None]


def _plan(export: RosterExport) -> _Plan:
    unique, verified = verified_identities(
        account.member.email for account in export.accounts if account.member.email
    )
    memberships = {
        slack_id: user_id
        for slack_id, user_id in Membership.objects.values_list("slack_user_id", "user_id")
    }
    assigned = {user_id for user_id in memberships.values() if user_id}
    counts = Counter(
        active=0,
        deactivated=0,
        matched=0,
        ambiguous=0,
        unmatched=0,
        new_memberships=0,
    )
    for key, value in export.excluded.items():
        counts[f"excluded_{key}"] = value
    bindings: dict[str, int | None] = {}
    user_id: int | None
    for account in export.accounts:
        member = account.member
        counts[account.state] += 1
        email = member.email.casefold()
        if member.slack_user_id in memberships:
            user_id = memberships[member.slack_user_id]
        else:
            counts["new_memberships"] += 1
            user_id = unique.get(email) if email else None
            if user_id in assigned:
                # Already bound to another Slack account: never pick one of two.
                user_id = None
            if user_id is not None:
                assigned.add(user_id)
            bindings[member.slack_user_id] = user_id
        if user_id:
            counts["matched"] += 1
        elif email and email in verified:
            counts["ambiguous"] += 1
        else:
            counts["unmatched"] += 1
    roster_ids = [account.member.slack_user_id for account in export.accounts]
    counts["website_banned_members"] = sum(
        Membership.objects.filter(
            slack_user_id__in=roster_ids[start : start + 500], banned_at__isnull=False
        ).count()
        for start in range(0, len(roster_ids), 500)
    )
    counts["website_banned_applications"] = Application.objects.filter(
        state=Application.State.BANNED
    ).count()
    counts["humans"] = counts[ACTIVE] + counts[DEACTIVATED]
    return _Plan(dict(counts), bindings)


def dry_run(export: RosterExport) -> dict[str, int]:
    """What an import would record; no database writes."""
    counts = _plan(export).counts
    counts["baseline_exists"] = int(
        RosterSnapshot.objects.filter(workspace_id=export.workspace_id, is_baseline=True).exists()
    )
    return counts


def record_failure(workspace_id: str, code: str) -> RosterSnapshot:
    """A failed or partial fetch is recorded as incomplete and never becomes the baseline."""
    return RosterSnapshot.objects.create(
        workspace_id=workspace_id[:32],
        captured_at=timezone.now(),
        complete=False,
        failure=code[:32],
    )


@transaction.atomic
def import_roster(export: RosterExport, captured_at=None) -> tuple[RosterSnapshot, dict]:
    """Idempotently upsert one complete export; returns the run record and readback."""
    captured_at = captured_at or timezone.now()
    # The graph lock serializes this import with polls, approvals and bans
    # (poll_joins takes the same lock inside its transaction).
    _lock()
    monitor, _ = MonitorState.objects.get_or_create(key="slack-joins")
    workspace = export.workspace_id
    establishes = not RosterSnapshot.objects.filter(
        workspace_id=workspace, is_baseline=True
    ).exists()
    plan = _plan(export)
    snapshot = RosterSnapshot.objects.create(
        workspace_id=workspace,
        captured_at=captured_at,
        complete=True,
        is_baseline=establishes,
        counts=plan.counts,
    )
    Membership.objects.bulk_create(
        [
            Membership(slack_user_id=slack_id, user_id=user_id)
            for slack_id, user_id in plan.bindings.items()
        ],
        batch_size=500,
    )
    # A ``bulk_create`` sends no signal: bump the newly bound learners so
    # their next render sees the Slack step done.
    if plan.bindings:
        from courses.services.learner_state import bump_learner_state

        bump_learner_state(user_ids=[user_id for user_id in plan.bindings.values() if user_id])
    memberships = dict(Membership.objects.values_list("slack_user_id", "pk"))
    rows = {row.slack_user_id: row for row in RosterMember.objects.filter(workspace_id=workspace)}
    created, updated = [], []
    for account in export.accounts:
        slack_id = account.member.slack_user_id
        row = rows.get(slack_id)
        if row is None:
            row = RosterMember(
                workspace_id=workspace,
                slack_user_id=slack_id,
                membership_id=memberships[slack_id],
                state_source="roster",
                state_recorded_at=captured_at,
                slack_state=account.state,
            )
            created.append(row)
        elif row.slack_state != account.state:
            row.slack_state = account.state
            row.state_source = "roster"
            row.state_recorded_at = captured_at
            row.moderator_ref = ""
        if establishes:
            row.baseline_snapshot = snapshot
            # Existing active humans are validated; deactivated accounts stay suspended.
            row.baseline_validated = account.state == ACTIVE
        row.last_snapshot = snapshot
        if row.pk:
            updated.append(row)
    RosterMember.objects.bulk_create(created, batch_size=500)
    RosterMember.objects.bulk_update(
        updated,
        [
            "slack_state",
            "state_source",
            "state_recorded_at",
            "moderator_ref",
            "baseline_snapshot",
            "baseline_validated",
            "last_snapshot",
        ],
        batch_size=500,
    )
    # Observed presence only; website bans (Membership.banned_at, banned applications)
    # are never read for writing here, so an import cannot clear one.
    for state, present in ((ACTIVE, True), (DEACTIVATED, False)):
        ids = [a.member.slack_user_id for a in export.accounts if a.state == state]
        for start in range(0, len(ids), 500):
            Membership.objects.filter(slack_user_id__in=ids[start : start + 500]).exclude(
                present=present
            ).update(present=present)
    historical = 0
    if monitor.baseline_at is None:
        # The single monitor baseline: active humans are historical joins. Deactivated
        # accounts get no observation, so a later reactivation is reported as a join.
        observed = set(JoinObservation.objects.values_list("slack_user_id", flat=True))
        additions = [
            JoinObservation(
                slack_user_id=account.member.slack_user_id,
                inviter_slack_id=account.member.inviter_slack_id,
                classification="historical",
            )
            for account in export.accounts
            if account.state == ACTIVE and account.member.slack_user_id not in observed
        ]
        JoinObservation.objects.bulk_create(additions, batch_size=500)
        historical = len(additions)
        monitor.baseline_at = captured_at
        monitor.last_success_at = captured_at
        monitor.save(update_fields=["baseline_at", "last_success_at"])
    edges = graph.backfill_recorded_sponsors()
    # Slack's documented guest inviter is the only provider evidence of who brought an
    # account in. Every other baseline member keeps an unknown inviter (no edge).
    with_edge = set(InvitationEdge.objects.values_list("invitee_id", flat=True))
    evidence = [
        InvitationEdge(
            voucher_id=memberships[account.member.inviter_slack_id],
            invitee_id=memberships[account.member.slack_user_id],
            source=InvitationEdge.Source.HISTORICAL,
        )
        for account in export.accounts
        if account.member.inviter_slack_id in memberships
        and account.member.inviter_slack_id != account.member.slack_user_id
        and memberships[account.member.slack_user_id] not in with_edge
    ]
    InvitationEdge.objects.bulk_create(evidence, batch_size=500)
    edges += len(evidence)
    snapshot.counts = {
        **plan.counts,
        "rows_created": len(created),
        "rows_updated": len(updated),
        "historical_observations": historical,
        "edges_recorded": edges,
    }
    snapshot.save(update_fields=["counts"])
    return snapshot, readback(snapshot, export)


def readback(snapshot: RosterSnapshot, export: RosterExport) -> dict:
    stored = Counter(
        RosterMember.objects.filter(
            workspace_id=snapshot.workspace_id, last_snapshot=snapshot
        ).values_list("slack_state", flat=True)
    )
    expected = Counter(account.state for account in export.accounts)
    total = RosterMember.objects.filter(workspace_id=snapshot.workspace_id).count()
    return {
        "readback_active": stored[ACTIVE],
        "readback_deactivated": stored[DEACTIVATED],
        "readback_workspace_rows": total,
        "readback_ok": int(
            stored[ACTIVE] == expected[ACTIVE] and stored[DEACTIVATED] == expected[DEACTIVATED]
        ),
    }


def fetch(client: SlackReadClient | None = None) -> RosterExport:
    return (client or client_from_settings()).roster()


__all__ = [
    "SlackReadError",
    "dry_run",
    "fetch",
    "import_roster",
    "readback",
    "record_failure",
    "verified_identities",
]
