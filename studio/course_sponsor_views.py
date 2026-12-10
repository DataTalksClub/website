"""Studio JSON adapters for a course family's sponsors."""

from __future__ import annotations

import json
from typing import Any

from community_base.kernel.services import ServiceContext
from django.http import JsonResponse

from courses.services.course_sponsors_admin import CourseSponsorAdminError
from management_registry import CAPABILITY_REGISTRY
from studio.auth import capability_required


def _run(request: Any, key: str, payload: dict[str, Any], slug: str) -> JsonResponse:
    capability = CAPABILITY_REGISTRY.require(key)
    context = ServiceContext.from_current(actor_ref=f"user:{request.user.pk}")
    try:
        result = capability.service(payload, course_slug=slug, context=context)
    except CourseSponsorAdminError as exc:
        return JsonResponse({"error": {"code": exc.code, "message": str(exc)}}, status=exc.status)
    return JsonResponse(result)


@capability_required("courses.sponsors.read")
def course_sponsors(request: Any, slug: str) -> JsonResponse:
    return _run(request, "courses.sponsors.read", {}, slug)


@capability_required("courses.sponsors.write")
def course_sponsors_set(request: Any, slug: str) -> JsonResponse:
    payload: dict[str, Any] = {}
    if request.content_type == "application/json" and request.body:
        try:
            decoded = json.loads(request.body.decode("utf-8"))
        except ValueError:
            decoded = None
        if not isinstance(decoded, dict):
            return JsonResponse(
                {"error": {"code": "invalid_json", "message": "Send a JSON object."}},
                status=400,
            )
        payload = decoded
    return _run(request, "courses.sponsors.write", payload, slug)
