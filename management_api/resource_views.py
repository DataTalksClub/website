"""Authenticated JSON adapters for resource page metadata."""

from __future__ import annotations

from typing import Any

from community_base.kernel.services import ServiceContext
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from content.resource_page_settings import ResourceSettingsError
from management_api.dispatch import admin_capability
from management_api.errors import APIError
from management_api.json_input import parse_json_object
from management_registry import CAPABILITY_REGISTRY


def _invoke(request: Any, action: str, payload: dict[str, Any], **kwargs: str) -> JsonResponse:
    context = ServiceContext.from_current(
        actor_ref=f"api_principal:{request.api_identity.principal.pk}",
        idempotency_key=request.headers.get("Idempotency-Key") or None,
    )
    capability = CAPABILITY_REGISTRY.require(f"resources.catalog.{action}")
    try:
        result = capability.service(payload, context=context, **kwargs)
    except ResourceSettingsError as exc:
        raise APIError(exc.status, exc.code, str(exc)) from exc
    response = JsonResponse(result)
    response["Cache-Control"] = "private, no-store"
    return response


@admin_capability("resources.catalog.list")
def resource_list(request: Any) -> JsonResponse:
    return _invoke(request, "list", {})


@admin_capability("resources.catalog.read")
def resource_read(request: Any, slug: str) -> JsonResponse:
    return _invoke(request, "read", {}, slug=slug)


@admin_capability("resources.catalog.update")
def resource_update(request: Any, slug: str) -> JsonResponse:
    return _invoke(request, "update", parse_json_object(request), slug=slug)


@csrf_exempt
def resource_detail(request: Any, slug: str) -> HttpResponse:
    if request.method in {"GET", "HEAD"}:
        return resource_read(request, slug)
    return resource_update(request, slug)


resource_detail.management_capability_keys = (  # type: ignore[attr-defined]
    "resources.catalog.read",
    "resources.catalog.update",
)
resource_detail.management_capability_views = {  # type: ignore[attr-defined]
    "GET": resource_read,
    "PATCH": resource_update,
}
