"""Authenticated JSON admin API views for event livestream automation."""

from __future__ import annotations

from typing import Any

from community_base.kernel.services import ServiceContext
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from management_api.dispatch import admin_capability
from management_api.errors import APIError
from management_api.json_input import parse_json_object
from management_registry import CAPABILITY_REGISTRY

from .services import LivestreamError


def _invoke(request: Any, key: str, payload: dict[str, Any], event_id: str) -> JsonResponse:
    capability = CAPABILITY_REGISTRY.require(key)
    context = ServiceContext.from_current(
        actor_ref=f"api_principal:{request.api_identity.principal.pk}"
    )
    try:
        result = capability.service(payload, event_id=event_id, context=context)
    except LivestreamError as exc:
        raise APIError(exc.status, exc.code, str(exc)) from exc
    return JsonResponse(result)


@admin_capability("events.livestream.read")
def livestream_detail(request: Any, event_id: str) -> JsonResponse:
    return _invoke(request, "events.livestream.read", {}, event_id)


@admin_capability("events.livestream.write")
def livestream_update(request: Any, event_id: str) -> JsonResponse:
    return _invoke(request, "events.livestream.write", parse_json_object(request), event_id)


@admin_capability("events.livestream.retry")
def livestream_retry(request: Any, event_id: str) -> JsonResponse:
    return _invoke(request, "events.livestream.retry", {}, event_id)


# Bearer-only API: like every admin item dispatcher, exempt from cookie CSRF.
@csrf_exempt
def livestream_item(request: Any, *args: Any, **kwargs: Any) -> HttpResponse:
    if request.method in {"GET", "HEAD"}:
        return livestream_detail(request, *args, **kwargs)
    return livestream_update(request, *args, **kwargs)


livestream_item.management_capability_keys = (  # type: ignore[attr-defined]
    "events.livestream.read",
    "events.livestream.write",
)
livestream_item.management_capability_views = {  # type: ignore[attr-defined]
    "GET": livestream_detail,
    "PUT": livestream_update,
}
