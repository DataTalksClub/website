"""Staff HTML adapter for join-flow suspension appeals (same services as the API)."""

import uuid

from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_http_methods

from studio.auth import capability_required

from . import joins
from .join_studio_views import _ERRORS, _invoke
from .management_services import SlackManagementError
from .models import JoinFlowAppeal, MemberJoinEvent
from .rate_limits import business_rate
from .studio_views import _error
from .views import private

_DATES = (
    "joined_at",
    "deactivation_confirmed_at",
    "decided_at",
    "reinstatement_requested_at",
    "reactivation_confirmed_at",
    "outcome_notified_at",
)


def _dated(row):
    return {
        **row,
        **{field: parse_datetime(row[field]) if row[field] else None for field in _DATES},
    }


@private
@capability_required("slack.appeals.list")
@require_http_methods(["GET", "HEAD"])
def appeals(request):
    query = {key: value for key, value in request.GET.dict().items() if key != "saved"}
    state = query.get("state", JoinFlowAppeal.State.OPEN)
    try:
        result = _invoke(request, "slack.appeals.list", query)
    except SlackManagementError as error:
        return _error(error, request)
    from .request_details import review_profiles

    suspension = dict(MemberJoinEvent.Suspension.choices)
    with_applications = [row for row in result["appeals"] if row["application"]]
    # One batched read: the name, company and links share one per-user info,
    # so the page costs two statements whatever its size.
    infos = review_profiles(row["user_id"] for row in with_applications)
    links = {user_id: info.get("links", []) for user_id, info in infos.items()}
    rows = [
        {
            **_dated(row),
            # The profile step's bio, name, company and links (intake 2955fb98).
            "application": {
                **row["application"],
                "name": infos.get(row["user_id"], {}).get("name", ""),
                "company": infos.get(row["user_id"], {}).get("company", ""),
                "profile_links": links.get(row["user_id"], []),
            }
            if row["application"]
            else None,
            "suspension_label": suspension.get(row["suspension"], ""),
            "reason_label": joins.reason_label(row["reason"]),
        }
        for row in result["appeals"]
    ]
    return render(
        request,
        "slack_access/appeals.html",
        {
            "appeals": rows,
            "state": state,
            "states": JoinFlowAppeal.State.choices,
            "next_after": result["next_after"],
            "saved": request.GET.get("saved", ""),
            "idempotency_key": uuid.uuid4(),
        },
    )


@private
@capability_required("slack.appeals.decide")
@business_rate
@require_http_methods(["POST"])
def decide(request):
    try:
        _invoke(
            request,
            "slack.appeals.decide",
            {
                "appeal_id": request.POST.get("appeal_id"),
                "action": request.POST.get("action"),
                "expected_state": request.POST.get("expected_state"),
            },
        )
    except _ERRORS as error:
        return _error(error, request)
    return redirect(f"{reverse('studio:slack-appeals')}?saved=decision")
