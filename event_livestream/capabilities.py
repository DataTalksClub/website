"""Management capabilities for event livestream automation."""

from __future__ import annotations

from typing import Any

from core.capabilities import (
    AdapterMetadata,
    Capability,
    ConcurrencyPolicy,
    IdempotencyPolicy,
    ServiceKind,
    staff_or_active_principal,
)

from .services import configure_livestream, get_livestream, retry_livestream

_REDACTED = ("authorization", "cookie", "csrfmiddlewaretoken")


def _factory() -> dict[str, Any]:
    return {"livestream": {}}


def _cap(
    *,
    key: str,
    description: str,
    kind: ServiceKind,
    service: Any,
    permission: str,
    studio_route: str,
    route: str,
    method: str,
    audit_action: str,
    request_schema: str | None = None,
    writable_fields: tuple[str, ...] = (),
    rate_class: str = "read",
) -> Capability:
    return Capability(
        key=key,
        description=description,
        service_kind=kind,
        service=service,
        django_permission=permission,
        studio=AdapterMetadata(
            route=studio_route,
            method="GET" if kind is ServiceKind.QUERY else "POST",
            operation_id=f"{key}.html",
        ),
        admin_api=AdapterMetadata(
            route=route,
            method=method,
            operation_id=key,
            scopes=(key,),
            result_schema="EventLivestreamResponse",
            request_schema=request_schema,
            writable_fields=writable_fields,
            rate_class=rate_class,
            rate_cost=1,
        ),
        idempotency=(
            IdempotencyPolicy.NONE if kind is ServiceKind.QUERY else IdempotencyPolicy.OPTIONAL
        ),
        concurrency=ConcurrencyPolicy.NONE,
        audit_action=audit_action,
        redacted_fields=_REDACTED,
        test_factory=_factory,
        function_policy=staff_or_active_principal,
    )


ROUTE = "/api/v1/admin/events/{event_id}/livestream"

LIVESTREAM_CAPABILITIES = (
    _cap(
        key="events.livestream.read",
        description="Read an event's livestream automation status",
        kind=ServiceKind.QUERY,
        service=get_livestream,
        permission="event_registrants.view_event_admin",
        studio_route="studio:event-livestream-read",
        route=ROUTE,
        method="GET",
        audit_action="events.livestream.viewed",
    ),
    _cap(
        key="events.livestream.write",
        description="Set an event's livestream automation mode and Zoom meeting",
        kind=ServiceKind.COMMAND,
        service=configure_livestream,
        permission="event_registrants.manage_events",
        studio_route="studio:event-livestream",
        route=ROUTE,
        method="PUT",
        audit_action="events.livestream.configured",
        request_schema="EventLivestreamUpdate",
        writable_fields=("mode", "zoom_meeting_id", "source_ref", "privacy"),
        rate_class="write",
    ),
    _cap(
        key="events.livestream.retry",
        description="Retry a failed livestream automation from its stored ids",
        kind=ServiceKind.COMMAND,
        service=retry_livestream,
        permission="event_registrants.manage_events",
        studio_route="studio:event-livestream-retry",
        route=f"{ROUTE}/retry",
        method="POST",
        audit_action="events.livestream.retried",
        rate_class="write",
    ),
)
