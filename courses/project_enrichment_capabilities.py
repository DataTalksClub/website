"""Management capabilities for the project gallery's repository enrichment.

``courses.project_enrichment.*`` read and write ``ProjectRepoEnrichment``
descriptions and tags without any model call (``dtc projects
enrichment``).  They ride on the project permissions: whoever may change a
course's projects may describe their submissions.
"""

from __future__ import annotations

from core.capabilities import (
    AdapterMetadata,
    Capability,
    ConcurrencyPolicy,
    IdempotencyPolicy,
    ServiceKind,
)
from courses.services.project_enrichment_admin import (
    import_project_enrichment,
    list_missing_enrichment,
    read_project_enrichment,
    set_project_enrichment,
)
from courses.services.project_facets_admin import (
    clear_project_facets,
    import_project_facets,
    list_facet_queue,
    read_facet_vocabulary,
    read_project_facets,
    set_project_facets,
)

_ROUTE = "/api/v1/admin/project-enrichment"
_RECORD_FIELDS = ("submission", "repo", "description", "tags", "source", "dry_run")


def _read_factory() -> dict:
    return {"repo": "", "submission": None, "enrichment": None, "submissions": []}


PROJECT_ENRICHMENT_READ = Capability(
    key="courses.project_enrichment.read",
    description="Read a submitted repository's gallery description and tags",
    service_kind=ServiceKind.QUERY,
    service=read_project_enrichment,
    django_permission="courses.view_project",
    studio=AdapterMetadata(
        route="studio:project-enrichment",
        method="GET",
        operation_id="courses.project_enrichment.read.html",
    ),
    admin_api=AdapterMetadata(
        route=_ROUTE,
        method="GET",
        operation_id="admin.courses.project_enrichment.read",
        scopes=("courses.project_enrichment.read",),
        result_schema="ProjectEnrichmentResponse",
        rate_class="read",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.NONE,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.project_enrichment.read",
    redacted_fields=("authorization", "cookie"),
    test_factory=_read_factory,
)

PROJECT_ENRICHMENT_SET = Capability(
    key="courses.project_enrichment.write",
    description="Set a submitted repository's gallery description and tags",
    service_kind=ServiceKind.COMMAND,
    service=set_project_enrichment,
    django_permission="courses.change_project",
    studio=AdapterMetadata(
        route="studio:project-enrichment-set",
        method="POST",
        operation_id="courses.project_enrichment.write.html",
        writable_fields=_RECORD_FIELDS,
    ),
    admin_api=AdapterMetadata(
        route=f"{_ROUTE}/set",
        method="POST",
        operation_id="admin.courses.project_enrichment.write",
        scopes=("courses.project_enrichment.write",),
        request_schema="ProjectEnrichmentSetRequest",
        result_schema="ProjectEnrichmentSetResponse",
        writable_fields=_RECORD_FIELDS,
        rate_class="write",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.OPTIONAL,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.project_enrichment.updated",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: {
        "repo": "",
        "submission": None,
        "result": "unchanged",
        "dry_run": False,
        "enrichment": None,
    },
)

PROJECT_ENRICHMENT_IMPORT = Capability(
    key="courses.project_enrichment.import",
    description="Bulk upsert repository gallery descriptions and tags (with dry run)",
    service_kind=ServiceKind.COMMAND,
    service=import_project_enrichment,
    django_permission="courses.change_project",
    studio=AdapterMetadata(
        route="studio:project-enrichment-import",
        method="POST",
        operation_id="courses.project_enrichment.import.html",
        writable_fields=("records", "dry_run"),
    ),
    admin_api=AdapterMetadata(
        route=f"{_ROUTE}/import",
        method="POST",
        operation_id="admin.courses.project_enrichment.import",
        scopes=("courses.project_enrichment.import",),
        request_schema="ProjectEnrichmentImportRequest",
        result_schema="ProjectEnrichmentImportResponse",
        writable_fields=("records", "dry_run"),
        rate_class="write",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.OPTIONAL,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.project_enrichment.imported",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: {
        "dry_run": False,
        "applied": False,
        "total": 0,
        "created": 0,
        "updated": 0,
        "unchanged": 0,
        "errors": [],
        "results": [],
    },
)

PROJECT_ENRICHMENT_MISSING = Capability(
    key="courses.project_enrichment.missing",
    description="List submitted repositories without a gallery description",
    service_kind=ServiceKind.QUERY,
    service=list_missing_enrichment,
    django_permission="courses.view_project",
    studio=AdapterMetadata(
        route="studio:project-enrichment-missing",
        method="GET",
        operation_id="courses.project_enrichment.missing.html",
    ),
    admin_api=AdapterMetadata(
        route=f"{_ROUTE}/missing",
        method="GET",
        operation_id="admin.courses.project_enrichment.missing",
        scopes=("courses.project_enrichment.missing",),
        result_schema="ProjectEnrichmentMissingResponse",
        rate_class="read",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.NONE,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.project_enrichment.missing",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: {"total": 0, "limit": 100, "offset": 0, "items": []},
)

_FACET_RECORD_FIELDS = (
    "repo",
    "schema",
    "course",
    "readme_state",
    "repo_kind",
    "facets",
    "confidence",
    "evidence",
    "unknown",
    "file_facets",
    "brief",
    "evidence_checked",
    "brief_sha256",
    "dry_run",
)


def _facets_factory() -> dict:
    return {
        "repo": "",
        "submission": None,
        "has_enrichment_row": False,
        "scopes": [],
        "facets_version": "",
        "facets_evidence_checked": "",
        "facets_extracted_at": None,
        "facets": {},
        "rows": [],
    }


PROJECT_FACETS_READ = Capability(
    key="courses.project_facets.read",
    description="Read a submitted repository's gallery facets with their evidence",
    service_kind=ServiceKind.QUERY,
    service=read_project_facets,
    django_permission="courses.view_project",
    studio=AdapterMetadata(
        route="studio:project-facets",
        method="GET",
        operation_id="courses.project_facets.read.html",
    ),
    admin_api=AdapterMetadata(
        route=f"{_ROUTE}/facets",
        method="GET",
        operation_id="admin.courses.project_facets.read",
        scopes=("courses.project_facets.read",),
        result_schema="ProjectFacetsResponse",
        rate_class="read",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.NONE,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.project_facets.read",
    redacted_fields=("authorization", "cookie"),
    test_factory=_facets_factory,
)

PROJECT_FACETS_SET = Capability(
    key="courses.project_facets.write",
    description="Replace a submitted repository's gallery facets (project-facets-v1)",
    service_kind=ServiceKind.COMMAND,
    service=set_project_facets,
    django_permission="courses.change_project",
    studio=AdapterMetadata(
        route="studio:project-facets-set",
        method="POST",
        operation_id="courses.project_facets.write.html",
        writable_fields=_FACET_RECORD_FIELDS,
    ),
    admin_api=AdapterMetadata(
        route=f"{_ROUTE}/facets",
        method="PUT",
        operation_id="admin.courses.project_facets.write",
        scopes=("courses.project_facets.write",),
        request_schema="ProjectFacetsRecord",
        result_schema="ProjectFacetsSetResponse",
        writable_fields=_FACET_RECORD_FIELDS,
        rate_class="write",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.OPTIONAL,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.project_facets.updated",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: {**_facets_factory(), "result": "unchanged", "dry_run": False},
)

PROJECT_FACETS_IMPORT = Capability(
    key="courses.project_facets.import",
    description="Bulk replace repository gallery facets, up to 100 per request (with dry run)",
    service_kind=ServiceKind.COMMAND,
    service=import_project_facets,
    django_permission="courses.change_project",
    studio=AdapterMetadata(
        route="studio:project-facets-import",
        method="POST",
        operation_id="courses.project_facets.import.html",
        writable_fields=("items", "dry_run"),
    ),
    admin_api=AdapterMetadata(
        route=f"{_ROUTE}/facets/import",
        method="POST",
        operation_id="admin.courses.project_facets.import",
        scopes=("courses.project_facets.import",),
        request_schema="ProjectFacetsImportRequest",
        result_schema="ProjectFacetsImportResponse",
        writable_fields=("items", "dry_run"),
        rate_class="write",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.OPTIONAL,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.project_facets.imported",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: {
        "dry_run": False,
        "total": 0,
        "created": 0,
        "updated": 0,
        "unchanged": 0,
        "rejected": 0,
        "results": [],
    },
)

PROJECT_FACETS_VOCABULARY = Capability(
    key="courses.project_facets.vocabulary",
    description="Read the project facet vocabulary and course scopes",
    service_kind=ServiceKind.QUERY,
    service=read_facet_vocabulary,
    django_permission="courses.view_project",
    studio=AdapterMetadata(
        route="studio:project-facets-vocabulary",
        method="GET",
        operation_id="courses.project_facets.vocabulary.html",
    ),
    admin_api=AdapterMetadata(
        route=f"{_ROUTE}/facets/vocabulary",
        method="GET",
        operation_id="admin.courses.project_facets.vocabulary",
        scopes=("courses.project_facets.vocabulary",),
        result_schema="ProjectFacetsVocabularyResponse",
        rate_class="read",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.NONE,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.project_facets.vocabulary",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: {"schema": "", "scope": None, "scopes": {}, "keys": [], "aliases": {}},
)

PROJECT_FACETS_QUEUE = Capability(
    key="courses.project_facets.queue",
    description="List repositories waiting for facet extraction",
    service_kind=ServiceKind.QUERY,
    service=list_facet_queue,
    django_permission="courses.view_project",
    studio=AdapterMetadata(
        route="studio:project-facets-queue",
        method="GET",
        operation_id="courses.project_facets.queue.html",
    ),
    admin_api=AdapterMetadata(
        route=f"{_ROUTE}/facets/queue",
        method="GET",
        operation_id="admin.courses.project_facets.queue",
        scopes=("courses.project_facets.queue",),
        result_schema="ProjectFacetsQueueResponse",
        rate_class="read",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.NONE,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.project_facets.queue",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: {"schema": "", "total": 0, "without_enrichment_row": 0, "items": []},
)

PROJECT_FACETS_CLEAR = Capability(
    key="courses.project_facets.clear",
    description="Clear stored gallery facets for up to 100 repositories (with dry run)",
    service_kind=ServiceKind.COMMAND,
    service=clear_project_facets,
    django_permission="courses.change_project",
    studio=AdapterMetadata(
        route="studio:project-facets-clear",
        method="POST",
        operation_id="courses.project_facets.clear.html",
        writable_fields=("repos", "dry_run"),
    ),
    admin_api=AdapterMetadata(
        route=f"{_ROUTE}/facets/clear",
        method="POST",
        operation_id="admin.courses.project_facets.clear",
        scopes=("courses.project_facets.clear",),
        request_schema="ProjectFacetsClearRequest",
        result_schema="ProjectFacetsClearResponse",
        writable_fields=("repos", "dry_run"),
        rate_class="write",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.OPTIONAL,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.project_facets.cleared",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: {
        "dry_run": False,
        "total": 0,
        "cleared": 0,
        "unchanged": 0,
        "not_found": 0,
        "rejected": 0,
        "results": [],
    },
)

PROJECT_ENRICHMENT_CAPABILITIES = (
    PROJECT_ENRICHMENT_READ,
    PROJECT_ENRICHMENT_SET,
    PROJECT_ENRICHMENT_IMPORT,
    PROJECT_ENRICHMENT_MISSING,
    PROJECT_FACETS_READ,
    PROJECT_FACETS_SET,
    PROJECT_FACETS_IMPORT,
    PROJECT_FACETS_CLEAR,
    PROJECT_FACETS_VOCABULARY,
    PROJECT_FACETS_QUEUE,
)
