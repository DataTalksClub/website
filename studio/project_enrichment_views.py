"""Studio JSON adapters for the project gallery's repository enrichment."""

from __future__ import annotations

import json
from typing import Any

from community_base.kernel.services import ServiceContext
from django.http import JsonResponse

from courses.services.project_enrichment_admin import ProjectEnrichmentAdminError
from management_registry import CAPABILITY_REGISTRY
from studio.auth import capability_required


def _run(request: Any, key: str, payload: dict[str, Any]) -> JsonResponse:
    capability = CAPABILITY_REGISTRY.require(key)
    context = ServiceContext.from_current(actor_ref=f"user:{request.user.pk}")
    try:
        result = capability.service(payload, context=context)
    except ProjectEnrichmentAdminError as exc:
        return JsonResponse({"error": {"code": exc.code, "message": str(exc)}}, status=exc.status)
    return JsonResponse(result)


def _body(request: Any) -> dict[str, Any] | JsonResponse:
    if request.content_type != "application/json" or not request.body:
        return {}
    try:
        decoded = json.loads(request.body.decode("utf-8"))
    except ValueError:
        decoded = None
    if not isinstance(decoded, dict):
        return JsonResponse(
            {"error": {"code": "invalid_json", "message": "Send a JSON object."}}, status=400
        )
    return decoded


@capability_required("courses.project_enrichment.read")
def project_enrichment(request: Any) -> JsonResponse:
    payload = {name: request.GET[name] for name in ("submission", "repo") if request.GET.get(name)}
    return _run(request, "courses.project_enrichment.read", payload)


@capability_required("courses.project_enrichment.write")
def project_enrichment_set(request: Any) -> JsonResponse:
    payload = _body(request)
    if isinstance(payload, JsonResponse):
        return payload
    return _run(request, "courses.project_enrichment.write", payload)


@capability_required("courses.project_enrichment.import")
def project_enrichment_import(request: Any) -> JsonResponse:
    payload = _body(request)
    if isinstance(payload, JsonResponse):
        return payload
    return _run(request, "courses.project_enrichment.import", payload)


@capability_required("courses.project_enrichment.missing")
def project_enrichment_missing(request: Any) -> JsonResponse:
    payload = {
        name: request.GET[name]
        for name in ("course", "cohort", "project", "limit", "offset")
        if request.GET.get(name)
    }
    return _run(request, "courses.project_enrichment.missing", payload)


@capability_required("courses.project_facets.read")
def project_facets(request: Any) -> JsonResponse:
    payload = {name: request.GET[name] for name in ("submission", "repo") if request.GET.get(name)}
    return _run(request, "courses.project_facets.read", payload)


@capability_required("courses.project_facets.write")
def project_facets_set(request: Any) -> JsonResponse:
    payload = _body(request)
    if isinstance(payload, JsonResponse):
        return payload
    return _run(request, "courses.project_facets.write", payload)


@capability_required("courses.project_facets.import")
def project_facets_import(request: Any) -> JsonResponse:
    payload = _body(request)
    if isinstance(payload, JsonResponse):
        return payload
    return _run(request, "courses.project_facets.import", payload)


@capability_required("courses.project_facets.clear")
def project_facets_clear(request: Any) -> JsonResponse:
    payload = _body(request)
    if isinstance(payload, JsonResponse):
        return payload
    return _run(request, "courses.project_facets.clear", payload)


@capability_required("courses.project_facets.vocabulary")
def project_facets_vocabulary(request: Any) -> JsonResponse:
    payload = {"course": request.GET["course"]} if request.GET.get("course") else {}
    return _run(request, "courses.project_facets.vocabulary", payload)


@capability_required("courses.project_facets.queue")
def project_facets_queue(request: Any) -> JsonResponse:
    payload = {
        name: request.GET[name]
        for name in ("course", "passed", "pending", "limit")
        if request.GET.get(name)
    }
    return _run(request, "courses.project_facets.queue", payload)
