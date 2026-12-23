"""Studio endpoints for previewing and reissuing one Slack invitation."""

import uuid

from django.shortcuts import render
from django.views.decorators.http import require_http_methods

from accounts.studio_authorization import has_explicit_permission
from studio.auth import capability_required

from .management_services import SlackManagementError
from .models import Application
from .rate_limits import business_rate
from .studio_views import _ACTION_ERRORS, _error, _invoke
from .views import private

_REASONS = {
    "not_approved": "The application is awaiting approval or has been closed.",
    "banned": "The applicant is barred from joining Slack.",
    "identity_ineligible": "The applicant needs an active, verified account.",
    "slack_active": "The applicant is already an active Slack member.",
    "joined": "The applicant already has a Slack membership on record.",
    "invite_active": "The applicant already has a current invitation.",
    "sponsor_revoked": "The original sponsor can no longer vouch for the applicant.",
    "approval_unproven": "The application needs verified approval evidence.",
    "destination_unchanged": "Verify the updated Slack destination before reissuing.",
    "reissue_limit": (
        "This applicant already received the maximum number of fresh invitations; "
        "add them to Slack by hand."
    ),
}


def _render_recovery(request, application_id, **context):
    applicant = (
        Application.objects.filter(public_id=application_id)
        .values("user_id", "user__first_name", "user__last_name")
        .first()
    )
    if applicant:
        context["user_id"] = applicant["user_id"]
        context["applicant_name"] = (
            f"{applicant['user__first_name']} {applicant['user__last_name']}".strip()
        )
    return render(
        request, "slack_access/invite_recovery.html", {"application_id": application_id, **context}
    )


@private
@capability_required("slack.invite_recovery.preview")
@require_http_methods(["GET", "HEAD"])
def preview(request):
    try:
        if set(request.GET) != {"application_id"}:
            raise SlackManagementError(400, "invalid_request", "Select one Slack application.")
        result = _invoke(request, "slack.invite_recovery.preview", request.GET.dict())
    except _ACTION_ERRORS as error:
        return _error(error, request)
    destination_needs_attention = not result["destination"]["usable"] or bool(
        result["excluded"]["destination_unchanged"]
    )
    return _render_recovery(
        request,
        request.GET["application_id"],
        destination=result["destination"],
        destination_needs_attention=destination_needs_attention,
        can_manage_destination=destination_needs_attention
        and has_explicit_permission(request.user, "slack_access.manage_invite_destination"),
        row=next(iter(result["applications"]), None),
        reasons=[_REASONS[reason] for reason, count in result["excluded"].items() if count],
        idempotency_key=uuid.uuid4(),
    )


@private
@capability_required("slack.invite_recovery.apply")
@business_rate
@require_http_methods(["POST"])
def apply(request):
    try:
        if request.GET:
            raise SlackManagementError(400, "invalid_request", "Unsupported query field.")
        result = _invoke(
            request,
            "slack.invite_recovery.apply",
            {
                "application_id": request.POST.get("application_id"),
                "confirmed": request.POST.get("confirmed") == "true",
                "scope_token": request.POST.get("scope_token"),
            },
        )
    except _ACTION_ERRORS as error:
        return _error(error, request)
    return _render_recovery(request, result["application_id"], result=result)
