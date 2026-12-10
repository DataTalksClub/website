"""Staff management API capabilities for website resource pages."""

from __future__ import annotations

from content import resource_page_settings as resources
from core.capabilities import (
    AdapterMetadata,
    Capability,
    ConcurrencyPolicy,
    IdempotencyPolicy,
    ServiceKind,
)

RESOURCE_SCOPES = (
    "resources.catalog.list",
    "resources.catalog.read",
    "resources.catalog.update",
)
_COLLECTION = "/api/v1/admin/resources"
_DETAIL = f"{_COLLECTION}/{{slug}}"


def _capability(
    action: str, description: str, route: str, service, *, write: bool = False
) -> Capability:
    key = f"resources.catalog.{action}"
    method = "PATCH" if write else "GET"
    return Capability(
        key=key,
        description=description,
        service_kind=ServiceKind.COMMAND if write else ServiceKind.QUERY,
        service=service,
        django_permission=f"content.{'change' if write else 'view'}_resourcepagesettings",
        studio=AdapterMetadata(
            route=f"studio:resources-{action}",
            method=method,
            operation_id=f"{key}.html",
            test_only=True,
        ),
        admin_api=AdapterMetadata(
            route=route,
            method=method,
            operation_id=f"admin.{key}",
            scopes=(key,),
            request_schema="ResourcePageUpdateRequest" if write else None,
            result_schema="ResourcePageListResponse"
            if action == "list"
            else "ResourcePageResponse",
            writable_fields=resources.WRITABLE_FIELDS if write else (),
            rate_class="write" if write else "read",
            rate_cost=2 if write else 1,
        ),
        idempotency=IdempotencyPolicy.OPTIONAL if write else IdempotencyPolicy.NONE,
        concurrency=ConcurrencyPolicy.NONE,
        audit_action="resources.catalog.updated" if write else key,
        redacted_fields=("authorization", "cookie", "target_url"),
        test_factory=lambda: (
            {"resources": []}
            if action == "list"
            else {
                "slug": "example",
                "page_url": "https://datatalks.club/resources/example",
                "delivery_kind": "generated_pdf",
                "inside": [],
                **dict.fromkeys(resources.TEXT_LIMITS, ""),
            }
        ),
    )


RESOURCE_CAPABILITIES = (
    _capability("list", "List published resource pages", _COLLECTION, resources.list_resources),
    _capability("read", "Read a published resource page", _DETAIL, resources.read_resource),
    _capability(
        "update", "Update a published resource page", _DETAIL, resources.update_resource, write=True
    ),
)
