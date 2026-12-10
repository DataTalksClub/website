"""Authenticated JSON admin API views for a course family's self-paced cohort."""

from __future__ import annotations

from typing import Any

from community_base.kernel.services import ServiceContext
from django.http import JsonResponse

from courses.services.self_paced_admin import SelfPacedAdminError
from management_api.dispatch import admin_capability
from management_api.errors import APIError
from management_api.json_input import parse_json_object
from management_registry import CAPABILITY_REGISTRY


def _invoke(request: Any, key: str, payload: dict[str, Any], *, course_slug: str) -> JsonResponse:
    capability = CAPABILITY_REGISTRY.require(key)
    identity = request.api_identity
    context = ServiceContext.from_current(
        actor_ref=f"api_principal:{identity.principal.pk}",
        idempotency_key=request.headers.get("Idempotency-Key") or None,
    )
    try:
        result = capability.service(payload, course_slug=course_slug, context=context)
    except SelfPacedAdminError as exc:
        raise APIError(exc.status, exc.code, str(exc)) from exc
    return JsonResponse(result, status=200)


@admin_capability("courses.self_paced.read")
def course_self_paced_read(request: Any, slug: str) -> JsonResponse:
    return _invoke(request, "courses.self_paced.read", {}, course_slug=slug)


@admin_capability("courses.self_paced.open")
def course_self_paced_open(request: Any, slug: str) -> JsonResponse:
    return _invoke(request, "courses.self_paced.open", parse_json_object(request), course_slug=slug)
