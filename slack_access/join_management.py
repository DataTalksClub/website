"""Join decisions and staff-recorded outcomes for Studio, the API and the CLI."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from community_base.kernel.services import ServiceContext
from django.db import transaction
from django.db.models import Count
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import enforcement, services
from .management_services import (
    SlackManagementError,
    _actor,
    _audit,
    _command,
    _integer,
    _page,
    _payload,
)
from .models import MemberJoinEvent

OUTCOMES = (
    MemberJoinEvent.Outcome.LEGITIMATE,
    MemberJoinEvent.Outcome.BYPASS,
    MemberJoinEvent.Outcome.UNKNOWN,
)
_LEGITIMATE = MemberJoinEvent.Outcome.LEGITIMATE
_BYPASS = MemberJoinEvent.Outcome.BYPASS


def _iso(value):
    return value.isoformat() if value else None


def _row(join: MemberJoinEvent, *, now: datetime) -> dict[str, Any]:
    queued_at = join.enforcement_requested_at
    deactivated_at = join.deactivation_confirmed_at
    elapsed = (
        max(0, int(((deactivated_at or now) - queued_at).total_seconds())) if queued_at else None
    )
    return {
        "id": join.pk,
        "event_id": join.event_id,
        "slack_user_id": join.slack_user_id,
        "event_time": join.event_time.isoformat(),
        "received_at": join.received_at.isoformat(),
        "classification": join.classification,
        "reason": join.reason,
        "intended_action": join.intended_action,
        "ban_status": join.ban_status,
        "email_present": join.email_present,
        "identity_ambiguous": join.identity_ambiguous,
        "matched_user_id": join.matched_user_id,
        "application_id": str(join.application.public_id) if join.application else None,
        "redeliveries": join.redeliveries,
        "outcome": join.outcome,
        "outcome_recorded_at": _iso(join.outcome_recorded_at),
        "moderator_item": join.moderator_id or None,
        "ban_requested_at": _iso(queued_at),
        "deactivation_confirmed_at": _iso(deactivated_at),
        "queued_at": _iso(queued_at),
        "deactivated_at": _iso(deactivated_at),
        "ban_delay_seconds": elapsed if deactivated_at else None,
        "pending_ban_age_seconds": elapsed if deactivated_at is None else None,
        "moderator_error": join.moderator_error,
        "suspension": join.suspension,
        "slack_status": join.slack_status,
        "notice": join.notice,
    }


def _agreement_from_tally(tally: dict[tuple[str, str], int], *, unrecorded: int) -> dict[str, int]:
    ban = MemberJoinEvent.IntendedAction.MODERATOR_BAN
    none = MemberJoinEvent.IntendedAction.NONE
    review = MemberJoinEvent.IntendedAction.REVIEW
    agreed = tally.get((ban, _BYPASS), 0) + tally.get((none, _LEGITIMATE), 0)
    false_ban = tally.get((ban, _LEGITIMATE), 0)
    missed = tally.get((none, _BYPASS), 0)
    return {
        "compared": agreed + false_ban + missed,
        "agreed": agreed,
        "would_ban_legitimate": false_ban,
        "missed_bypass": missed,
        "review_legitimate": tally.get((review, _LEGITIMATE), 0),
        "review_bypass": tally.get((review, _BYPASS), 0),
        "unknown": sum(
            total
            for (_action, outcome), total in tally.items()
            if outcome == MemberJoinEvent.Outcome.UNKNOWN
        ),
        "unrecorded": unrecorded,
    }


def _summary_counts() -> tuple[dict[str, dict[str, int]], dict[str, int]]:
    """Coalesce classification, intended_action, outcome and agreement counts into one query."""

    buckets = list(
        MemberJoinEvent.objects.values_list("classification", "intended_action", "outcome")
        .annotate(total=Count("pk"))
        .order_by()
    )
    by_classification = {value: 0 for value in MemberJoinEvent.Classification.values}
    by_action = {value: 0 for value in MemberJoinEvent.IntendedAction.values}
    by_outcome = {value: 0 for value in MemberJoinEvent.Outcome.values}
    tally: dict[tuple[str, str], int] = {}
    unrecorded = 0
    for classification, action, outcome, total in buckets:
        if classification in by_classification:
            by_classification[classification] += total
        if action in by_action:
            by_action[action] += total
        if outcome in by_outcome:
            by_outcome[outcome] += total
        if outcome == "":
            unrecorded += total
        else:
            tally[(action, outcome)] = tally.get((action, outcome), 0) + total
    counts = {
        "classification": by_classification,
        "intended_action": by_action,
        "outcome": {"unrecorded" if key == "" else key: value for key, value in by_outcome.items()},
    }
    return counts, _agreement_from_tally(tally, unrecorded=unrecorded)


def agreement() -> dict[str, int]:
    """Compare intended actions with recorded outcomes.

    An intended moderator ban agrees with a confirmed bypass; no intended action
    agrees with a confirmed legitimate join. Review items and ``unknown``
    outcomes are counted separately and never as agreement.
    """

    return _summary_counts()[1]


def _since(value):
    try:
        date = parse_datetime(value) if isinstance(value, str) else None
    except ValueError:
        date = None
    if date is None or timezone.is_naive(date):
        raise SlackManagementError(400, "invalid_since", "Use an ISO timestamp with an offset.")
    return date


def member_join_report(payload, *, context: ServiceContext):
    actor = _actor(context)
    _payload(payload, {"after", "limit", "classification", "outcome", "since", "join_id"})
    after, limit = _page(payload)
    query = MemberJoinEvent.objects.all()
    if "join_id" in payload:
        query = query.filter(pk=_integer(payload["join_id"]))
    if "since" in payload:
        query = query.filter(event_time__gte=_since(payload["since"]))
    classification = payload.get("classification")
    if classification is not None:
        if (
            not isinstance(classification, str)
            or classification not in MemberJoinEvent.Classification.values
        ):
            raise SlackManagementError(
                400, "invalid_classification", "Choose a join classification."
            )
        query = query.filter(classification=classification)
    outcome = payload.get("outcome")
    if outcome is not None:
        if not isinstance(outcome, str) or outcome not in {"unrecorded", *OUTCOMES}:
            raise SlackManagementError(400, "invalid_outcome", "Choose a recorded outcome.")
        query = query.filter(outcome="" if outcome == "unrecorded" else outcome)
    # Newest first: ``after`` is the smallest id already shown (0 = first page).
    if after:
        query = query.filter(pk__lt=after)
    rows = list(query.select_related("application").order_by("-pk")[: limit + 1])
    counts, agreement_summary = _summary_counts()
    _audit(
        "slack.member_joins.report", context, actor, metadata={"row_count": min(len(rows), limit)}
    )
    now = timezone.now()
    return {
        "status": {"moderator_configured": enforcement.connected()},
        "counts": counts,
        "agreement": agreement_summary,
        "joins": [_row(row, now=now) for row in rows[:limit]],
        "next_after": rows[limit - 1].pk if len(rows) > limit else None,
    }


def record_outcome(payload, *, context: ServiceContext):
    actor = _actor(context)
    _payload(payload, {"join_id", "outcome"})
    join_id = _integer(payload.get("join_id"))
    outcome = payload.get("outcome")
    if not isinstance(outcome, str) or outcome not in OUTCOMES:
        raise SlackManagementError(
            400, "invalid_outcome", "Use confirmed_legitimate, confirmed_bypass or unknown."
        )

    @transaction.atomic
    def effect():
        services._lock()  # Serializes with ingestion and every other Slack decision.
        join = MemberJoinEvent.objects.filter(pk=join_id).first()
        if join is None:
            raise SlackManagementError(404, "not_found", "The join was not found.")
        join.outcome = outcome
        join.outcome_recorded_at = timezone.now()
        join.outcome_recorded_by = services._actor_user(actor)
        join.save(update_fields=["outcome", "outcome_recorded_at", "outcome_recorded_by"])
        return {
            "id": join.pk,
            "classification": join.classification,
            "intended_action": join.intended_action,
            "outcome": join.outcome,
            "outcome_recorded_at": join.outcome_recorded_at.isoformat(),
        }

    return _command("slack.member_joins.outcome", payload, context, actor, effect)
