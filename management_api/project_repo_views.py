"""Authenticated JSON admin API for project repository availability."""

from __future__ import annotations

from typing import Any

from community_base.kernel.services import ServiceContext
from django.http import JsonResponse

from courses.services.project_repo_status_admin import ProjectRepoStatusError
from management_api.dispatch import admin_capability
from management_api.errors import APIError
from management_api.json_input import parse_json_object
from management_registry import CAPABILITY_REGISTRY


def _invoke(request: Any, key: str, payload: dict[str, Any], **kwargs: Any) -> JsonResponse:
    context = ServiceContext.from_current(
        actor_ref=f"api_principal:{request.api_identity.principal.pk}",
        idempotency_key=request.headers.get("Idempotency-Key") or None,
    )
    capability = CAPABILITY_REGISTRY.require(key)
    try:
        result = capability.service(payload, context=context, **kwargs)
    except ProjectRepoStatusError as exc:
        raise APIError(exc.status, exc.code, str(exc)) from exc
    response = JsonResponse(result)
    response["Cache-Control"] = "private, no-store"
    return response


@admin_capability("courses.project_repos.list")
def project_repo_list(request: Any) -> JsonResponse:
    return _invoke(
        request,
        "courses.project_repos.list",
        {},
        status=request.GET.get("status", ""),
        course=request.GET.get("course", ""),
    )


@admin_capability("courses.project_repos.update")
def project_repo_update(request: Any, submission_id: int) -> JsonResponse:
    return _invoke(
        request,
        "courses.project_repos.update",
        parse_json_object(request),
        submission_id=submission_id,
    )
