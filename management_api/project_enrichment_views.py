"""Authenticated JSON admin API views for the project gallery's repository enrichment."""

from __future__ import annotations

from typing import Any

from community_base.kernel.services import ServiceContext
from django.http import JsonResponse

from courses.services.project_enrichment_admin import ProjectEnrichmentAdminError
from management_api.dispatch import admin_capability
from management_api.errors import APIError
from management_api.json_input import parse_json_object
from management_registry import CAPABILITY_REGISTRY

#: A bulk import carries up to 500 records; the CLI sends batches well under this.
IMPORT_MAX_BYTES = 1_048_576
_READ_PARAMS = ("submission", "repo")
_MISSING_PARAMS = ("course", "cohort", "project", "limit", "offset")
#: A facet record carries the brief it was read from (README text, up to
#: ~24k characters); an import carries up to 100 of them.
FACETS_SET_MAX_BYTES = 262_144
FACETS_IMPORT_MAX_BYTES = 8_388_608


def _invoke(request: Any, key: str, payload: dict[str, Any]) -> JsonResponse:
    capability = CAPABILITY_REGISTRY.require(key)
    identity = request.api_identity
    context = ServiceContext.from_current(
        actor_ref=f"api_principal:{identity.principal.pk}",
        idempotency_key=request.headers.get("Idempotency-Key") or None,
    )
    try:
        result = capability.service(payload, context=context)
    except ProjectEnrichmentAdminError as exc:
        raise APIError(exc.status, exc.code, str(exc)) from exc
    return JsonResponse(result, status=200)


def _query(request: Any, names: tuple[str, ...]) -> dict[str, Any]:
    unknown = set(request.GET) - set(names)
    if unknown:
        raise APIError(400, "invalid_query", "The query parameters are invalid.")
    return {name: request.GET[name] for name in names if request.GET.get(name)}


@admin_capability("courses.project_enrichment.read")
def project_enrichment(request: Any) -> JsonResponse:
    return _invoke(request, "courses.project_enrichment.read", _query(request, _READ_PARAMS))


@admin_capability("courses.project_enrichment.write")
def project_enrichment_set(request: Any) -> JsonResponse:
    return _invoke(request, "courses.project_enrichment.write", parse_json_object(request))


@admin_capability("courses.project_enrichment.import")
def project_enrichment_import(request: Any) -> JsonResponse:
    payload = parse_json_object(request, max_bytes=IMPORT_MAX_BYTES)
    return _invoke(request, "courses.project_enrichment.import", payload)


@admin_capability("courses.project_enrichment.missing")
def project_enrichment_missing(request: Any) -> JsonResponse:
    return _invoke(request, "courses.project_enrichment.missing", _query(request, _MISSING_PARAMS))


@admin_capability("courses.project_facets.read")
def project_facets(request: Any) -> JsonResponse:
    return _invoke(request, "courses.project_facets.read", _query(request, _READ_PARAMS))


@admin_capability("courses.project_facets.write")
def project_facets_set(request: Any) -> JsonResponse:
    payload = parse_json_object(request, max_bytes=FACETS_SET_MAX_BYTES)
    return _invoke(request, "courses.project_facets.write", payload)


@admin_capability("courses.project_facets.import")
def project_facets_import(request: Any) -> JsonResponse:
    payload = parse_json_object(request, max_bytes=FACETS_IMPORT_MAX_BYTES)
    return _invoke(request, "courses.project_facets.import", payload)


@admin_capability("courses.project_facets.clear")
def project_facets_clear(request: Any) -> JsonResponse:
    payload = parse_json_object(request, max_bytes=IMPORT_MAX_BYTES)
    return _invoke(request, "courses.project_facets.clear", payload)


@admin_capability("courses.project_facets.vocabulary")
def project_facets_vocabulary(request: Any) -> JsonResponse:
    return _invoke(request, "courses.project_facets.vocabulary", _query(request, ("course",)))


@admin_capability("courses.project_facets.queue")
def project_facets_queue(request: Any) -> JsonResponse:
    params = _query(request, ("course", "passed", "pending", "limit"))
    return _invoke(request, "courses.project_facets.queue", params)
