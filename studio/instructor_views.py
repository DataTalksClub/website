"""Studio adapters for a course family's instructor list."""

from __future__ import annotations

from community_base.kernel.services import ServiceContext
from django.http import JsonResponse

from courses.services.instructors_admin import InstructorsAdminError
from management_registry import CAPABILITY_REGISTRY
from studio.auth import capability_required


def _run(request, key: str, payload: dict, slug: str):
    capability = CAPABILITY_REGISTRY.require(key)
    context = ServiceContext.from_current(actor_ref=f"user:{request.user.pk}")
    try:
        result = capability.service(payload, course_slug=slug, context=context)
    except InstructorsAdminError as exc:
        return JsonResponse({"error": {"code": exc.code, "message": str(exc)}}, status=exc.status)
    return JsonResponse(result)


@capability_required("courses.instructors.read")
def course_instructors(request, slug: str):
    return _run(request, "courses.instructors.read", {}, slug)


@capability_required("courses.instructors.set")
def course_instructors_set(request, slug: str):
    # The list arrives as one JSON-encoded form field.
    return _run(request, "courses.instructors.set", request.POST.dict(), slug)
