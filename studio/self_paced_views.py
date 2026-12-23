"""Studio adapters for a course family's self-paced cohort."""

from __future__ import annotations

from community_base.kernel.services import ServiceContext
from django.http import HttpResponseForbidden, JsonResponse

from accounts.course_operator_scope import can_operate_course_slug
from courses.services.self_paced_admin import SelfPacedAdminError
from management_registry import CAPABILITY_REGISTRY
from studio.auth import capability_required


def _run(request, key: str, payload: dict, slug: str):
    if not can_operate_course_slug(request.user, slug):
        return HttpResponseForbidden("Studio access denied")
    capability = CAPABILITY_REGISTRY.require(key)
    context = ServiceContext.from_current(actor_ref=f"user:{request.user.pk}")
    try:
        result = capability.service(payload, course_slug=slug, context=context)
    except SelfPacedAdminError as exc:
        return JsonResponse({"error": {"code": exc.code, "message": str(exc)}}, status=exc.status)
    return JsonResponse(result)


@capability_required("courses.self_paced.read")
def course_self_paced(request, slug: str):
    return _run(request, "courses.self_paced.read", {}, slug)


@capability_required("courses.self_paced.open")
def course_self_paced_open(request, slug: str):
    return _run(request, "courses.self_paced.open", request.POST.dict(), slug)
