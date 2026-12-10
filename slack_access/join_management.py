"""Authorized observation report, outcome recording and mode switch for reported joins.

Shared by the Studio HTML adapter and the bearer admin API (see
``join_capabilities``). The outcome is the operator's record of what actually
happened to a join, so the callback's classifications can be compared with
real outcomes before enforcement is switched on.
"""

from __future__ import annotations

from typing import Any

from community_base.kernel.services import ServiceContext
from django.db import transaction
from django.db.models import Count
from django.utils import timezone

from core.audit import AuditWriteContext
from core.idempotency import hash_idempotency_key
from core.models import RevisionConflict
from management_auth.models import APIPrincipal

from . import enforcement, join_settings, services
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

MODE_PERMISSION = "slack_access.manage_join_enforcement"
OUTCOMES = (
    MemberJoinEvent.Outcome.LEGITIMATE,
    MemberJoinEvent.Outcome.BYPASS,
    MemberJoinEvent.Outcome.UNKNOWN,
)
_LEGITIMATE = MemberJoinEvent.Outcome.LEGITIMATE
_BYPASS = MemberJoinEvent.Outcome.BYPASS


def _iso(value):
    return value.isoformat() if value else None


def _row(join: MemberJoinEvent) -> dict[str, Any]:
    return {
        "id": join.pk,
        "event_id": join.event_id,
        "slack_user_id": join.slack_user_id,
        "event_time": join.event_time.isoformat(),
        "received_at": join.received_at.isoformat(),
        "classification": join.classification,
        "reason": join.reason,
        "intended_action": join.intended_action,
        "mode": join.mode,
        "enforcement": join.enforcement,
        "email_present": join.email_present,
        "identity_ambiguous": join.identity_ambiguous,
        "matched_user_id": join.matched_user_id,
        "application_id": str(join.application.public_id) if join.application else None,
        "redeliveries": join.redeliveries,
        "outcome": join.outcome,
        "outcome_recorded_at": _iso(join.outcome_recorded_at),
        "moderator_item": bool(join.moderator_id),
        "moderator_error": join.moderator_error,
        "suspension": join.suspension,
        "slack_status": join.slack_status,
        "notice": join.notice,
    }


def _counts(field: str, choices) -> dict[str, int]:
    found = dict(MemberJoinEvent.objects.values_list(field).annotate(total=Count("pk")).order_by())
    return {value: found.get(value, 0) for value in choices}


def agreement() -> dict[str, int]:
    """Compare intended actions with recorded outcomes.

    An intended moderator ban agrees with a confirmed bypass; no intended action
    agrees with a confirmed legitimate join. Review items and ``unknown``
    outcomes are counted separately and never as agreement.
    """

    rows = (
        MemberJoinEvent.objects.exclude(outcome="")
        .values_list("intended_action", "outcome")
        .annotate(total=Count("pk"))
        .order_by()
    )
    tally = {(action, outcome): total for action, outcome, total in rows}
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
        "unrecorded": MemberJoinEvent.objects.filter(outcome="").count(),
    }


def mode_status() -> dict[str, Any]:
    mode = join_settings.current_mode()
    connected = enforcement.connected()
    return {
        "enforcement_connected": connected,
        "mode": mode.mode,
        # What ingestion actually does: enforce acts only while Moderator is configured.
        "effective_mode": mode.mode if connected else join_settings.OBSERVE,
        "enforced_since": _iso(mode.enforced_since),
        "revision": mode.revision,
    }


def member_join_report(payload, *, context: ServiceContext):
    actor = _actor(context)
    _payload(payload, {"after", "limit", "classification", "outcome"})
    after, limit = _page(payload)
    query = MemberJoinEvent.objects.all()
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
    _audit(
        "slack.member_joins.report", context, actor, metadata={"row_count": min(len(rows), limit)}
    )
    return {
        "mode": mode_status(),
        "counts": {
            "classification": _counts("classification", MemberJoinEvent.Classification.values),
            "intended_action": _counts("intended_action", MemberJoinEvent.IntendedAction.values),
            "outcome": {
                "unrecorded" if key == "" else key: value
                for key, value in _counts("outcome", MemberJoinEvent.Outcome.values).items()
            },
        },
        "agreement": agreement(),
        "joins": [_row(row) for row in rows[:limit]],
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


def set_mode(payload, *, context: ServiceContext):
    actor = _actor(context, permission=MODE_PERMISSION)
    _payload(payload, {"mode", "expected_revision"})
    mode = payload.get("mode")
    if not isinstance(mode, str) or mode not in join_settings.MODES:
        raise SlackManagementError(400, "invalid_mode", "Use observe or enforce.")
    expected = _integer(payload.get("expected_revision"), minimum=0)
    if mode == join_settings.ENFORCE and not enforcement.connected():
        raise SlackManagementError(
            409, "enforcement_not_connected", enforcement.NOT_CONNECTED_MESSAGE
        )

    @transaction.atomic
    def effect():
        principal_id = actor.pk if isinstance(actor, APIPrincipal) else None
        audit = AuditWriteContext.from_service_context(
            context,
            actor_id=actor.user_id if isinstance(actor, APIPrincipal) else actor.pk,
            api_principal_id=principal_id,
            idempotency_key_hash=hash_idempotency_key(
                f"slack.member_joins.mode:{context.actor_ref}", context.idempotency_key
            ),
        )
        try:
            join_settings.set_mode(
                mode,
                expected_revision=expected,
                source="admin_api" if principal_id else "studio",
                context=audit,
            )
        except enforcement.EnforcementNotConnected:
            raise SlackManagementError(
                409, "enforcement_not_connected", enforcement.NOT_CONNECTED_MESSAGE
            ) from None
        except RevisionConflict:
            raise SlackManagementError(
                409, "revision_conflict", "The mode changed; reload and review."
            ) from None
        return mode_status()

    return _command("slack.member_joins.mode", payload, context, actor, effect)
