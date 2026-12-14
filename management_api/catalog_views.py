"""Authenticated JSON admin API views for course family catalogue fields."""

from __future__ import annotations

from typing import Any

from community_base.kernel.services import ServiceContext
from django.http import JsonResponse

from academy.report import AcademyReportError
from courses.services.course_catalog_admin import CourseCatalogError
from courses.services.registration_totals_admin import CourseRegistrationTotalsError
from management_api.dispatch import admin_capability
from management_api.errors import APIError
from management_api.json_input import parse_json_object
from management_registry import CAPABILITY_REGISTRY


def _context(request: Any) -> ServiceContext:
    return ServiceContext.from_current(
        actor_ref=f"api_principal:{request.api_identity.principal.pk}",
        idempotency_key=request.headers.get("Idempotency-Key") or None,
    )


@admin_capability("courses.catalog.list")
def course_catalog_list(request: Any) -> JsonResponse:
    capability = CAPABILITY_REGISTRY.require("courses.catalog.list")
    return JsonResponse(capability.service({}, context=_context(request)), status=200)


@admin_capability("courses.registrations.totals")
def course_registration_totals(request: Any) -> JsonResponse:
    """Registration rows grouped by cohort, with baselines and grand totals."""
    capability = CAPABILITY_REGISTRY.require("courses.registrations.totals")
    try:
        result = capability.service(request.GET.dict(), context=_context(request))
    except CourseRegistrationTotalsError as exc:
        raise APIError(exc.status, exc.code, str(exc)) from exc
    return JsonResponse(result, status=200)


@admin_capability("academy.report")
def academy_report(request: Any) -> JsonResponse:
    """Academy page-view counters and signup counts (aggregates only)."""
    capability = CAPABILITY_REGISTRY.require("academy.report")
    try:
        result = capability.service(request.GET.dict(), context=_context(request))
    except AcademyReportError as exc:
        raise APIError(exc.status, exc.code, str(exc)) from exc
    return JsonResponse(result, status=200)


@admin_capability("courses.catalog.read")
def course_catalog_read(request: Any, slug: str) -> JsonResponse:
    capability = CAPABILITY_REGISTRY.require("courses.catalog.read")
    try:
        result = capability.service({}, course_slug=slug, context=_context(request))
    except CourseCatalogError as exc:
        raise APIError(exc.status, exc.code, str(exc)) from exc
    return JsonResponse(result, status=200)


@admin_capability("courses.catalog.update")
def course_catalog_update(request: Any, slug: str) -> JsonResponse:
    capability = CAPABILITY_REGISTRY.require("courses.catalog.update")
    try:
        result = capability.service(
            parse_json_object(request), course_slug=slug, context=_context(request)
        )
    except CourseCatalogError as exc:
        raise APIError(exc.status, exc.code, str(exc)) from exc
    return JsonResponse(result, status=200)


def _invoke_project(request: Any, key: str, payload: dict[str, Any], **ids: str) -> JsonResponse:
    capability = CAPABILITY_REGISTRY.require(key)
    try:
        result = capability.service(
            payload,
            course_slug=ids["slug"],
            cohort=ids["cohort"],
            project=ids["project"],
            context=_context(request),
        )
    except CourseCatalogError as exc:
        raise APIError(exc.status, exc.code, str(exc)) from exc
    return JsonResponse(result, status=200)


@admin_capability("courses.project.read")
def cohort_project_read(request: Any, slug: str, cohort: str, project: str) -> JsonResponse:
    return _invoke_project(
        request, "courses.project.read", {}, slug=slug, cohort=cohort, project=project
    )


@admin_capability("courses.project.update")
def cohort_project_update(request: Any, slug: str, cohort: str, project: str) -> JsonResponse:
    return _invoke_project(
        request,
        "courses.project.update",
        parse_json_object(request),
        slug=slug,
        cohort=cohort,
        project=project,
    )
