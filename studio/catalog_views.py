"""Studio adapters for course family catalogue fields."""

from __future__ import annotations

from typing import Any

from community_base.kernel.services import ServiceContext
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render

from courses.services.course_catalog_admin import (
    BOOL_FIELDS,
    PROJECT_WRITABLE_FIELDS,
    WRITABLE_FIELDS,
    CourseCatalogError,
)
from courses.services.registration_totals_admin import CourseRegistrationTotalsError
from management_registry import CAPABILITY_REGISTRY
from studio.auth import capability_required


def _context(request: HttpRequest) -> ServiceContext:
    return ServiceContext.from_current(actor_ref=f"user:{request.user.pk}")


def _error(exc: CourseCatalogError) -> JsonResponse:
    return JsonResponse({"error": {"code": exc.code, "message": str(exc)}}, status=exc.status)


def _form_payload(request: HttpRequest) -> dict[str, Any]:
    """Form posts carry strings; lists are comma-separated, a blank length clears it.

    A checkbox posts ``on`` when ticked and anything else (``off``, blank) for no.
    """

    payload: dict[str, Any] = {}
    for field in WRITABLE_FIELDS:
        if field not in request.POST:
            continue
        value = request.POST[field]
        if field in {"tools", "fits"}:
            payload[field] = [item.strip() for item in value.split(",") if item.strip()]
        elif field == "duration_weeks":
            payload[field] = int(value) if value.strip().isdigit() else None
        elif field in BOOL_FIELDS:
            payload[field] = value.strip().lower() == "on"
        else:
            payload[field] = value
    return payload


@capability_required("courses.registrations.totals")
def course_registration_totals(request: HttpRequest) -> HttpResponse:
    capability = CAPABILITY_REGISTRY.require("courses.registrations.totals")
    try:
        report = capability.service(request.GET.dict(), context=_context(request))
    except CourseRegistrationTotalsError as exc:
        raise Http404(str(exc)) from exc
    return render(request, "studio/course_registration_totals.html", {"report": report})


@capability_required("courses.catalog.list")
def course_catalog_list(request: HttpRequest) -> JsonResponse:
    capability = CAPABILITY_REGISTRY.require("courses.catalog.list")
    return JsonResponse(capability.service({}, context=_context(request)))


@capability_required("courses.catalog.read")
def course_catalog(request: HttpRequest, slug: str) -> JsonResponse:
    capability = CAPABILITY_REGISTRY.require("courses.catalog.read")
    try:
        return JsonResponse(capability.service({}, course_slug=slug, context=_context(request)))
    except CourseCatalogError as exc:
        return _error(exc)


@capability_required("courses.catalog.update")
def course_catalog_update(request: HttpRequest, slug: str) -> JsonResponse:
    capability = CAPABILITY_REGISTRY.require("courses.catalog.update")
    try:
        result = capability.service(
            _form_payload(request), course_slug=slug, context=_context(request)
        )
    except CourseCatalogError as exc:
        return _error(exc)
    return JsonResponse(result)


@capability_required("courses.project.read")
def cohort_project(request: HttpRequest, slug: str, cohort: str, project: str) -> JsonResponse:
    capability = CAPABILITY_REGISTRY.require("courses.project.read")
    try:
        return JsonResponse(
            capability.service(
                {}, course_slug=slug, cohort=cohort, project=project, context=_context(request)
            )
        )
    except CourseCatalogError as exc:
        return _error(exc)


@capability_required("courses.project.update")
def cohort_project_update(
    request: HttpRequest, slug: str, cohort: str, project: str
) -> JsonResponse:
    capability = CAPABILITY_REGISTRY.require("courses.project.update")
    payload = {
        field: request.POST[field] for field in PROJECT_WRITABLE_FIELDS if field in request.POST
    }
    try:
        result = capability.service(
            payload, course_slug=slug, cohort=cohort, project=project, context=_context(request)
        )
    except CourseCatalogError as exc:
        return _error(exc)
    return JsonResponse(result)
