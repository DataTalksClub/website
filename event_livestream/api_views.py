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

from .rehearsals import RehearsalError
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


def _invoke_rehearsal(
    request: Any, key: str, payload: dict[str, Any], rehearsal_id: str | None = None
) -> JsonResponse:
    capability = CAPABILITY_REGISTRY.require(key)
    context = ServiceContext.from_current(
        actor_ref=f"api_principal:{request.api_identity.principal.pk}"
    )
    try:
        if rehearsal_id is None:
            result = capability.service(payload, context=context)
        else:
            result = capability.service(payload, rehearsal_id=rehearsal_id, context=context)
    except RehearsalError as exc:
        raise APIError(exc.status, exc.code, str(exc)) from exc
    return JsonResponse(result)


@admin_capability("events.livestream.rehearsals.create")
def rehearsal_create(request: Any) -> JsonResponse:
    return _invoke_rehearsal(
        request, "events.livestream.rehearsals.create", parse_json_object(request)
    )


@admin_capability("events.livestream.rehearsals.read")
def rehearsal_detail(request: Any, rehearsal_id: str) -> JsonResponse:
    return _invoke_rehearsal(request, "events.livestream.rehearsals.read", {}, rehearsal_id)


@admin_capability("events.livestream.rehearsals.finish")
def rehearsal_finish(request: Any, rehearsal_id: str) -> JsonResponse:
    return _invoke_rehearsal(request, "events.livestream.rehearsals.finish", {}, rehearsal_id)


@admin_capability("events.livestream.rehearsals.cleanup")
def rehearsal_cleanup(request: Any, rehearsal_id: str) -> JsonResponse:
    return _invoke_rehearsal(request, "events.livestream.rehearsals.cleanup", {}, rehearsal_id)


@csrf_exempt
def rehearsal_collection(request: Any, *args: Any, **kwargs: Any) -> HttpResponse:
    return rehearsal_create(request, *args, **kwargs)


rehearsal_collection.management_capability_keys = (  # type: ignore[attr-defined]
    "events.livestream.rehearsals.create",
)
rehearsal_collection.management_capability_views = {  # type: ignore[attr-defined]
    "POST": rehearsal_create,
}


@csrf_exempt
def rehearsal_item(request: Any, *args: Any, **kwargs: Any) -> HttpResponse:
    return rehearsal_detail(request, *args, **kwargs)


rehearsal_item.management_capability_keys = (  # type: ignore[attr-defined]
    "events.livestream.rehearsals.read",
)
rehearsal_item.management_capability_views = {  # type: ignore[attr-defined]
    "GET": rehearsal_detail,
}


@csrf_exempt
def rehearsal_finish_view(request: Any, *args: Any, **kwargs: Any) -> HttpResponse:
    return rehearsal_finish(request, *args, **kwargs)


rehearsal_finish_view.management_capability_keys = (  # type: ignore[attr-defined]
    "events.livestream.rehearsals.finish",
)
rehearsal_finish_view.management_capability_views = {  # type: ignore[attr-defined]
    "POST": rehearsal_finish,
}


@csrf_exempt
def rehearsal_cleanup_view(request: Any, *args: Any, **kwargs: Any) -> HttpResponse:
    return rehearsal_cleanup(request, *args, **kwargs)


rehearsal_cleanup_view.management_capability_keys = (  # type: ignore[attr-defined]
    "events.livestream.rehearsals.cleanup",
)
rehearsal_cleanup_view.management_capability_views = {  # type: ignore[attr-defined]
    "POST": rehearsal_cleanup,
}
