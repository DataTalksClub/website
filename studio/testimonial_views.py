"""Studio JSON adapter that adds or edits one site-wide testimonial."""

from __future__ import annotations

import json
from typing import Any

from community_base.kernel.services import ServiceContext
from django.http import JsonResponse

from courses.services.testimonials_admin import TestimonialAdminError
from management_registry import CAPABILITY_REGISTRY
from studio.auth import capability_required


@capability_required("site.testimonials.write")
def testimonial_set(request: Any) -> JsonResponse:
    try:
        decoded = json.loads(request.body.decode("utf-8")) if request.body else None
    except ValueError:
        decoded = None
    if not isinstance(decoded, dict):
        return JsonResponse(
            {"error": {"code": "invalid_json", "message": "Send a JSON object."}},
            status=400,
        )
    capability = CAPABILITY_REGISTRY.require("site.testimonials.write")
    context = ServiceContext.from_current(actor_ref=f"user:{request.user.pk}")
    try:
        result = capability.service(decoded, context=context)
    except TestimonialAdminError as exc:
        return JsonResponse({"error": {"code": exc.code, "message": str(exc)}}, status=exc.status)
    return JsonResponse(result)
