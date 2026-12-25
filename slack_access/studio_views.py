"""Staff HTML adapters over the same registered services as the management API."""

import uuid

from community_base.kernel.services import ServiceContext
from community_base.studio.impersonation import SESSION_KEY as IMPERSONATOR_SESSION_KEY
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_http_methods

from core.capabilities import ServiceKind
from core.db_router import caught_up_replica_reads, post_write_standby_reads
from core.idempotency import IdempotencyConflict, IdempotencyInProgress
from management_registry import CAPABILITY_REGISTRY
from studio.auth import audit_capability_denial, capability_required

from .management_services import (
    SlackManagementError,
    capture_review_queue_preloaded,
    use_studio_principal,
)
from .models import Application, JoinObservation, Suspension
from .moderator_decisions import StaffApprovalDenied, review_queue_context
from .rate_limits import business_rate
from .services import LINKEDIN_CHECKLIST, appealing
from .views import private


def _invoke(request, key, payload):
    for source in (request.GET, request.POST):
        if any(len(values) != 1 for _, values in source.lists()):
            raise SlackManagementError(400, "invalid_request", "Use each field once.")
    if request.method == "POST":
        allowed = {"csrfmiddlewaretoken", "idempotency_key"}
        if key == "slack.applications.review":
            allowed |= {"application_id", "action", "expected_state", "reason"}
        elif key == "slack.applications.linkedin_review":
            allowed |= {"application_id", "outcome", "issue", "expected_status", *LINKEDIN_CHECKS}
        elif key == "slack.branches.suspend":
            allowed |= {
                "slack_user_id",
                "confirmed",
                "expected_count",
                "scope_token",
                "moderator_ref",
            }
        elif key == "slack.members.slack_status":
            allowed |= {"slack_user_id", "slack_state", "moderator_ref"}
        elif key == "slack.destination.rotate":
            allowed |= {"invite_url"}
        elif key == "slack.invite_recovery.apply":
            allowed |= {"application_id", "confirmed", "scope_token"}
        if set(request.POST) - allowed:
            raise SlackManagementError(400, "invalid_request", "Unsupported form field.")
    context = ServiceContext.from_current(
        actor_ref=f"user:{request.user.pk}",
        idempotency_key=request.POST.get("idempotency_key") if request.method == "POST" else None,
    )
    with use_studio_principal(
        getattr(request, "studio_principal", None),
        impersonator_id=request.session.get(IMPERSONATOR_SESSION_KEY),
    ):
        return CAPABILITY_REGISTRY.require(key).service(payload, context=context)


def _error(error, request):
    principal = getattr(request, "studio_principal", None)
    if principal and principal.capability.service_kind is ServiceKind.COMMAND:
        actor = None
        if isinstance(error, SlackManagementError) and error.code == StaffApprovalDenied.code:
            impersonator_id = request.session.get(IMPERSONATOR_SESSION_KEY)
            if impersonator_id is not None:
                actor = get_user_model().objects.filter(pk=impersonator_id).first()
        audit_capability_denial(
            request,
            capability_key=principal.capability.key,
            reason=(
                error.code
                if isinstance(error, SlackManagementError)
                else "permission_denied"
                if isinstance(error, PermissionDenied)
                else "idempotency_conflict"
                if isinstance(error, (IdempotencyConflict, IdempotencyInProgress))
                else "invalid_request"
            ),
            idempotency_key=request.POST.get("idempotency_key", ""),
            actor=actor,
        )
    if isinstance(error, PermissionDenied):
        return HttpResponse("Slack management permission is denied.", status=403)
    if isinstance(error, SlackManagementError):
        return HttpResponse(error.message, status=error.status)
    if isinstance(error, ValueError):
        return HttpResponse("Invalid management request.", status=400)
    return HttpResponse(
        "This command conflicts with an earlier submission. Reload and review.", status=409
    )


def _integer(value):
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


@private
@capability_required("slack.applications.list")
@require_http_methods(["GET", "HEAD"])
def review(request):
    # The capability check and the list audit both write (the staff session
    # touch and the audit row), which pins the rest of a GET to the primary.
    # Neither write changes what this page reads, so the service reads ride
    # the standby again once it has replayed the session touch, and the queue
    # context and render ride it again once it has replayed the audit row.
    try:
        with capture_review_queue_preloaded() as preloaded:
            with caught_up_replica_reads():
                result = _invoke(
                    request, "slack.applications.list", {"state": "pending", **request.GET.dict()}
                )
    except SlackManagementError as error:
        return _error(error, request)
    # The list audit just wrote one AuditEvent row that nothing below reads
    # back, so the render must not wait for the standby to replay it. A
    # caught-up block here would poll the primary LSN plus the standby and,
    # with healthy replay lag (p50 9 ms), almost always find the fresh LSN
    # unreplayed and pin the whole render -- template plus context
    # processors -- to the remote primary over WireGuard. post_write rides
    # the standby for tables this request never wrote instead (inert when
    # the request arrived pinned or runs in a transaction, so those stay on
    # the primary). Route-local: the service audit and its row are unchanged.
    with post_write_standby_reads():
        return render(
            request,
            "slack_access/review.html",
            review_queue_context(result, preloaded=preloaded),
        )


@private
@capability_required("slack.applications.review")
@business_rate
@require_http_methods(["POST"])
def review_action(request):
    payload = {
        field: request.POST.get(field) for field in ("application_id", "action", "expected_state")
    }
    if payload["action"] == "reject" and request.POST.get("reason"):
        payload["reason"] = request.POST["reason"]
    try:
        _invoke(request, "slack.applications.review", payload)
    except (
        SlackManagementError,
        IdempotencyConflict,
        IdempotencyInProgress,
        ValueError,
        PermissionDenied,
    ) as error:
        return _error(error, request)
    return redirect("studio:slack-review")


_JOIN_LABELS = dict(JoinObservation._meta.get_field("classification").flatchoices)
_ACTION_ERRORS = (
    SlackManagementError,
    IdempotencyConflict,
    IdempotencyInProgress,
    ValueError,
    PermissionDenied,
)


#: The reviewer checklist checkboxes, one per ``services.LINKEDIN_CHECKLIST`` item.
LINKEDIN_CHECKS = tuple(f"check_{item}" for item in LINKEDIN_CHECKLIST)


@private
@capability_required("slack.applications.linkedin_review")
@business_rate
@require_http_methods(["POST"])
def linkedin_review_action(request):
    outcome = request.POST.get("outcome")
    payload = {
        "application_id": request.POST.get("application_id"),
        "outcome": outcome,
        "expected_status": request.POST.get("expected_status"),
    }
    if outcome == "verify":
        payload["checklist"] = {
            item: request.POST.get(f"check_{item}") == "on" for item in LINKEDIN_CHECKLIST
        }
    else:
        payload["issue"] = request.POST.get("issue", "")
    try:
        _invoke(request, "slack.applications.linkedin_review", payload)
    except _ACTION_ERRORS as error:
        return _error(error, request)
    # Evidence on a join-flow appeal is reviewed from the appeals page: return there.
    application = Application.objects.filter(
        public_id=payload["application_id"], suspension=Suspension.JOIN_FLOW
    ).first()
    if application is not None and appealing(application):
        return redirect("studio:slack-appeals")
    return redirect("studio:slack-review")


@private
@capability_required("slack.branches.preview")
@require_http_methods(["GET", "HEAD"])
def moderation(request):
    preview = None
    if request.GET.get("slack_user_id"):
        try:
            preview = _invoke(
                request,
                "slack.branches.preview",
                {"slack_user_id": request.GET.get("slack_user_id")},
            )
        except SlackManagementError as error:
            return _error(error, request)
    with caught_up_replica_reads():
        return render(
            request,
            "slack_access/moderation.html",
            {
                "preview": preview,
                # The Slack-outcome form follows the website suspension, never precedes it.
                "preview_suspended": preview is not None
                and all(member["website_banned"] for member in preview["members"]),
                "idempotency_key": uuid.uuid4(),
            },
        )


@private
@capability_required("slack.branches.suspend")
@business_rate
@require_http_methods(["POST"])
def moderation_action(request):
    try:
        result = _invoke(
            request,
            "slack.branches.suspend",
            {
                "slack_user_id": request.POST.get("slack_user_id"),
                "confirmed": request.POST.get("confirmed") == "true",
                "expected_count": _integer(request.POST.get("expected_count")),
                "scope_token": request.POST.get("scope_token"),
                "moderator_ref": request.POST.get("moderator_ref", ""),
            },
        )
    except _ACTION_ERRORS as error:
        return _error(error, request)
    return render(
        request,
        "slack_access/moderation.html",
        {"suspended": result, "idempotency_key": uuid.uuid4()},
    )


@private
@capability_required("slack.members.slack_status")
@business_rate
@require_http_methods(["POST"])
def member_status(request):
    try:
        result = _invoke(
            request,
            "slack.members.slack_status",
            {
                "slack_user_id": request.POST.get("slack_user_id"),
                "slack_state": request.POST.get("slack_state"),
                "moderator_ref": request.POST.get("moderator_ref", ""),
            },
        )
    except _ACTION_ERRORS as error:
        return _error(error, request)
    return render(request, "slack_access/moderation.html", {"status": result})


@private
@capability_required("slack.joins.report")
@require_http_methods(["GET", "HEAD"])
def report(request):
    try:
        with caught_up_replica_reads():
            result = _invoke(request, "slack.joins.report", request.GET.dict())
    except SlackManagementError as error:
        return _error(error, request)
    with caught_up_replica_reads():
        return render(
            request,
            "slack_access/report.html",
            {
                "observations": [
                    {
                        **join,
                        "classification": _JOIN_LABELS[join["classification"]],
                        "observed_at": parse_datetime(join["observed_at"]),
                        "joined_at": parse_datetime(join["joined_at"])
                        if join["joined_at"]
                        else None,
                    }
                    for join in result["joins"]
                ],
                "monitor": {
                    key: parse_datetime(value) if isinstance(value, str) else value
                    for key, value in result["monitor"].items()
                },
                "next_after": result["next_after"],
            },
        )


def _render_destination(request, *, error="", saved=False, status=200):
    # A read after a POST must not reuse the command's form fields or key.
    context = ServiceContext.from_current(actor_ref=f"user:{request.user.pk}")
    with (
        use_studio_principal(getattr(request, "studio_principal", None)),
        caught_up_replica_reads(),
    ):
        result = CAPABILITY_REGISTRY.require("slack.destination.status").service(
            {}, context=context
        )
    if result["rotated_at"]:
        result = {**result, "rotated_at": parse_datetime(result["rotated_at"])}
    with caught_up_replica_reads():
        return render(
            request,
            "slack_access/destination.html",
            {
                "destination": result,
                "error": error,
                "saved": saved,
                "idempotency_key": uuid.uuid4(),
            },
            status=status,
        )


@private
@capability_required("slack.destination.status")
@require_http_methods(["GET", "HEAD"])
def destination(request):
    if request.GET:
        return HttpResponse("Invalid management request.", status=400)
    try:
        return _render_destination(request, saved=False)
    except (SlackManagementError, PermissionDenied) as error:
        return _error(error, request)


@private
@capability_required("slack.destination.rotate")
@business_rate
@require_http_methods(["POST"])
def destination_rotate(request):
    try:
        _invoke(
            request,
            "slack.destination.rotate",
            {"invite_url": request.POST.get("invite_url", "")},
        )
    except SlackManagementError as error:
        if error.code != "invalid_destination":
            return _error(error, request)
        _error(error, request)  # Audit the refused command, then show the form again.
        return _render_destination(request, error=error.message, status=400)
    except (IdempotencyConflict, IdempotencyInProgress, ValueError, PermissionDenied) as error:
        return _error(error, request)
    return _render_destination(request, saved=True)
