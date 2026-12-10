"""Staff HTML adapter for the reported-join observation report (same services as the API)."""

import uuid

from community_base.kernel.services import ServiceContext
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_http_methods

from core.idempotency import IdempotencyConflict, IdempotencyInProgress
from management_registry import CAPABILITY_REGISTRY
from studio.auth import capability_required, has_studio_capability

from . import enforcement
from .joins import reason_label
from .management_services import SlackManagementError
from .models import MemberJoinEvent
from .rate_limits import business_rate
from .studio_views import _error
from .views import private

_POST_FIELDS = {
    "slack.member_joins.outcome": {"join_id", "outcome"},
    "slack.member_joins.mode": {"mode", "expected_revision", "confirmed"},
    "slack.appeals.decide": {"appeal_id", "action", "expected_state"},
}
_ERRORS = (
    SlackManagementError,
    IdempotencyConflict,
    IdempotencyInProgress,
    ValueError,
    PermissionDenied,
)


def _invoke(request, key, payload):
    for source in (request.GET, request.POST):
        if any(len(values) != 1 for _, values in source.lists()):
            raise SlackManagementError(400, "invalid_request", "Use each field once.")
    if request.method == "POST":
        allowed = {"csrfmiddlewaretoken", "idempotency_key", *_POST_FIELDS.get(key, ())}
        if set(request.POST) - allowed:
            raise SlackManagementError(400, "invalid_request", "Unsupported form field.")
    context = ServiceContext.from_current(
        actor_ref=f"user:{request.user.pk}",
        idempotency_key=request.POST.get("idempotency_key") if request.method == "POST" else None,
    )
    return CAPABILITY_REGISTRY.require(key).service(payload, context=context)


def _dates(row, *fields):
    return {
        **row,
        **{field: parse_datetime(row[field]) if row[field] else None for field in fields},
    }


@private
@capability_required("slack.member_joins.report")
@require_http_methods(["GET", "HEAD"])
def report(request):
    query = {key: value for key, value in request.GET.dict().items() if key != "saved"}
    try:
        result = _invoke(request, "slack.member_joins.report", query)
    except SlackManagementError as error:
        return _error(error, request)
    labels = {
        "classification": dict(MemberJoinEvent.Classification.choices),
        "intended_action": dict(MemberJoinEvent.IntendedAction.choices),
        "enforcement": dict(MemberJoinEvent.Enforcement.choices),
        "outcome": dict(MemberJoinEvent.Outcome.choices),
        "suspension": dict(MemberJoinEvent.Suspension.choices),
        "notice": dict(MemberJoinEvent.Notice.choices),
    }
    joins = [
        {
            **_dates(row, "event_time", "outcome_recorded_at"),
            "classification_label": labels["classification"][row["classification"]],
            "intended_action_label": labels["intended_action"][row["intended_action"]],
            "enforcement_label": labels["enforcement"][row["enforcement"]],
            "outcome_label": labels["outcome"][row["outcome"]],
            "reason_label": reason_label(row["reason"]),
            "suspension_label": labels["suspension"][row["suspension"]]
            if row["suspension"]
            else "",
            "notice_label": labels["notice"][row["notice"]] if row["notice"] else "",
        }
        for row in result["joins"]
    ]
    counts = result["counts"]
    return render(
        request,
        "slack_access/member_joins.html",
        {
            "mode": _dates(result["mode"], "enforced_since"),
            "can_switch_mode": has_studio_capability(request, "slack.member_joins.mode"),
            "enforcement_connected": result["mode"]["enforcement_connected"],
            "not_connected_message": enforcement.NOT_CONNECTED_MESSAGE,
            "classification_counts": [
                (labels["classification"][key], value)
                for key, value in counts["classification"].items()
            ],
            "action_counts": [
                (labels["intended_action"][key], value)
                for key, value in counts["intended_action"].items()
            ],
            "agreement": result["agreement"],
            "joins": joins,
            # Short labels keep the select readable in a table cell.
            "outcomes": [
                (MemberJoinEvent.Outcome.LEGITIMATE, "Legitimate"),
                (MemberJoinEvent.Outcome.BYPASS, "Bypass"),
                (MemberJoinEvent.Outcome.UNKNOWN, "Unknown"),
            ],
            "next_after": result["next_after"],
            "saved": request.GET.get("saved", ""),
            "idempotency_key": uuid.uuid4(),
        },
    )


@private
@capability_required("slack.member_joins.outcome")
@business_rate
@require_http_methods(["POST"])
def outcome(request):
    try:
        _invoke(
            request,
            "slack.member_joins.outcome",
            {"join_id": request.POST.get("join_id"), "outcome": request.POST.get("outcome")},
        )
    except _ERRORS as error:
        return _error(error, request)
    return redirect(f"{reverse('studio:slack-member-joins')}?saved=outcome")


@private
@capability_required("slack.member_joins.mode")
@business_rate
@require_http_methods(["POST"])
def mode(request):
    selected = request.POST.get("mode")
    try:
        if selected == "enforce" and not enforcement.connected():
            raise SlackManagementError(
                409, "enforcement_not_connected", enforcement.NOT_CONNECTED_MESSAGE
            )
        if selected == "enforce" and request.POST.get("confirmed") != "true":
            raise SlackManagementError(
                400, "confirmation_required", "Confirm before switching to enforce."
            )
        _invoke(
            request,
            "slack.member_joins.mode",
            {"mode": selected, "expected_revision": request.POST.get("expected_revision")},
        )
    except _ERRORS as error:
        return _error(error, request)
    return redirect(f"{reverse('studio:slack-member-joins')}?saved=mode")
