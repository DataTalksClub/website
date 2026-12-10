"""Staff HTML adapter for already-member reconciliation (same services as the API)."""

import uuid

from community_base.kernel.services import ServiceContext
from django.core.exceptions import PermissionDenied
from django.shortcuts import render
from django.views.decorators.http import require_http_methods

from core.idempotency import IdempotencyConflict, IdempotencyInProgress
from management_registry import CAPABILITY_REGISTRY
from studio.auth import capability_required

from .management_services import SlackManagementError
from .rate_limits import business_rate
from .studio_views import _error, _integer
from .views import private

_POST_FIELDS = {
    "csrfmiddlewaretoken",
    "idempotency_key",
    "confirmed",
    "expected_count",
    "scope_token",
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
    if request.method == "POST" and set(request.POST) - _POST_FIELDS:
        raise SlackManagementError(400, "invalid_request", "Unsupported form field.")
    context = ServiceContext.from_current(
        actor_ref=f"user:{request.user.pk}",
        idempotency_key=request.POST.get("idempotency_key") if request.method == "POST" else None,
    )
    return CAPABILITY_REGISTRY.require(key).service(payload, context=context)


@private
@capability_required("slack.reconciliation.preview")
@require_http_methods(["GET", "HEAD"])
def review(request):
    try:
        preview = _invoke(request, "slack.reconciliation.preview", request.GET.dict())
    except _ERRORS as error:
        return _error(error, request)
    return render(
        request,
        "slack_access/reconciliation.html",
        {"preview": preview, "idempotency_key": uuid.uuid4()},
    )


@private
@capability_required("slack.reconciliation.apply")
@business_rate
@require_http_methods(["POST"])
def confirm(request):
    try:
        result = _invoke(
            request,
            "slack.reconciliation.apply",
            {
                "confirmed": request.POST.get("confirmed") == "true",
                "expected_count": _integer(request.POST.get("expected_count")),
                "scope_token": request.POST.get("scope_token"),
            },
        )
    except _ERRORS as error:
        return _error(error, request)
    return render(request, "slack_access/reconciliation.html", {"result": result})
