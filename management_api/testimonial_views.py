"""Authenticated JSON admin API view that adds or edits one site-wide testimonial."""

from __future__ import annotations

from typing import Any

from community_base.kernel.services import ServiceContext
from django.http import JsonResponse

from courses.services.testimonials_admin import TestimonialAdminError
from management_api.dispatch import admin_capability
from management_api.errors import APIError
from management_api.json_input import parse_json_object
from management_registry import CAPABILITY_REGISTRY


@admin_capability("site.testimonials.write")
def testimonial_set(request: Any) -> JsonResponse:
    capability = CAPABILITY_REGISTRY.require("site.testimonials.write")
    identity = request.api_identity
    context = ServiceContext.from_current(
        actor_ref=f"api_principal:{identity.principal.pk}",
        idempotency_key=request.headers.get("Idempotency-Key") or None,
    )
    payload = parse_json_object(request) if request.body else {}
    try:
        result = capability.service(payload, context=context)
    except TestimonialAdminError as exc:
        raise APIError(exc.status, exc.code, str(exc)) from exc
    return JsonResponse(result, status=200)
