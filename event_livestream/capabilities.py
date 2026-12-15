"""Management capabilities for event livestream automation."""

from __future__ import annotations

import uuid
from typing import Any

from community_base.events.models import Event
from community_base.kernel.services import ServiceContext

from core.capabilities import (
    AdapterMetadata,
    Capability,
    ConcurrencyPolicy,
    IdempotencyPolicy,
    ServiceKind,
    staff_or_active_principal,
)

from .models import EventLivestream
from .services import (
    LivestreamError,
    configure_livestream,
    retry_livestream,
    serialize,
)


def _read_livestream(
    payload: dict[str, Any] | None = None,
    *,
    event_id: uuid.UUID | str,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    """Read an event's livestream state in one LEFT OUTER JOIN query.

    Most events have no ``EventLivestream`` row yet; resolving ``Event`` with
    ``select_related("livestream")`` handles configured rows, missing rows, and
    unknown event refs (404) in a single read-router query instead of an INNER
    JOIN followed by a fallback ``Event`` lookup.
    """

    del payload, context
    events = Event.objects.select_related("livestream").defer(
        "description", "description_html", "materials", "tags"
    )
    if isinstance(event_id, uuid.UUID):
        event = events.filter(content_id=event_id).order_by().first()
    elif isinstance(event_id, int) or (isinstance(event_id, str) and event_id.isdigit()):
        event = events.filter(public_id=int(event_id)).order_by().first()
    elif isinstance(event_id, str):
        try:
            parsed = uuid.UUID(event_id)
        except ValueError:
            event = events.filter(slug=event_id).first()
        else:
            event = events.filter(content_id=parsed).order_by().first()
    else:
        event = None
    if event is None:
        raise LivestreamError("Unknown event.", status=404, code="not_found")
    try:
        row = event.livestream
    except EventLivestream.DoesNotExist:
        row = EventLivestream(event=event)
    return {"livestream": serialize(row)}


_REDACTED = ("authorization", "cookie", "csrfmiddlewaretoken")


def _factory() -> dict[str, Any]:
    return {"livestream": {}}


def _rehearsal_factory() -> dict[str, Any]:
    return {"rehearsal": {}}


def _rehearsal_create_service(
    payload: dict[str, Any] | None = None,
    *,
    context: Any | None = None,
) -> dict[str, Any]:
    from .rehearsals import create_rehearsal

    return create_rehearsal(payload, context=context)


def _rehearsal_read_service(
    payload: dict[str, Any] | None = None,
    *,
    rehearsal_id: uuid.UUID | str,
    context: Any | None = None,
) -> dict[str, Any]:
    from .rehearsals import get_rehearsal

    del payload, context
    return get_rehearsal(rehearsal_id=rehearsal_id)


def _rehearsal_finish_service(
    payload: dict[str, Any] | None = None,
    *,
    rehearsal_id: uuid.UUID | str,
    context: Any | None = None,
) -> dict[str, Any]:
    from .rehearsals import finish_rehearsal

    del payload, context
    return finish_rehearsal(rehearsal_id=rehearsal_id)


def _rehearsal_cleanup_service(
    payload: dict[str, Any] | None = None,
    *,
    rehearsal_id: uuid.UUID | str,
    context: Any | None = None,
) -> dict[str, Any]:
    from .rehearsals import delete_rehearsal_local

    del payload, context
    return delete_rehearsal_local(rehearsal_id=rehearsal_id)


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

REHEARSAL_ROUTE = "/api/v1/admin/livestream-rehearsals"

LIVESTREAM_CAPABILITIES = (
    _cap(
        key="events.livestream.read",
        description="Read an event's livestream automation status",
        kind=ServiceKind.QUERY,
        service=_read_livestream,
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

LIVESTREAM_REHEARSAL_CAPABILITIES = (
    Capability(
        key="events.livestream.rehearsals.create",
        description="Create or reuse an isolated unlisted rehearsal by idempotency key",
        service_kind=ServiceKind.COMMAND,
        service=_rehearsal_create_service,
        django_permission="event_registrants.manage_events",
        studio=AdapterMetadata(
            route="studio:event-livestream-rehearsal-create",
            method="POST",
            operation_id="events.livestream.rehearsals.create.html",
        ),
        admin_api=AdapterMetadata(
            route=REHEARSAL_ROUTE,
            method="POST",
            operation_id="events.livestream.rehearsals.create",
            scopes=("events.livestream.rehearsals.create",),
            result_schema="LivestreamRehearsalResponse",
            request_schema="LivestreamRehearsalCreate",
            writable_fields=("idempotency_key", "scheduled_start", "title", "zoom_meeting_id"),
            rate_class="write",
            rate_cost=1,
        ),
        idempotency=IdempotencyPolicy.OPTIONAL,
        concurrency=ConcurrencyPolicy.NONE,
        audit_action="events.livestream.rehearsal.created",
        redacted_fields=_REDACTED,
        test_factory=_rehearsal_factory,
        function_policy=staff_or_active_principal,
    ),
    Capability(
        key="events.livestream.rehearsals.read",
        description="Read an isolated unlisted rehearsal (read-only)",
        service_kind=ServiceKind.QUERY,
        service=_rehearsal_read_service,
        django_permission="event_registrants.view_event_admin",
        studio=AdapterMetadata(
            route="studio:event-livestream-rehearsal-read",
            method="GET",
            operation_id="events.livestream.rehearsals.read.html",
        ),
        admin_api=AdapterMetadata(
            route=f"{REHEARSAL_ROUTE}/{{rehearsal_id}}",
            method="GET",
            operation_id="events.livestream.rehearsals.read",
            scopes=("events.livestream.rehearsals.read",),
            result_schema="LivestreamRehearsalResponse",
            rate_class="read",
            rate_cost=1,
        ),
        idempotency=IdempotencyPolicy.NONE,
        concurrency=ConcurrencyPolicy.NONE,
        audit_action="events.livestream.rehearsal.viewed",
        redacted_fields=_REDACTED,
        test_factory=_rehearsal_factory,
        function_policy=staff_or_active_principal,
    ),
    Capability(
        key="events.livestream.rehearsals.finish",
        description="Finish an isolated rehearsal preserving its Unlisted replay",
        service_kind=ServiceKind.COMMAND,
        service=_rehearsal_finish_service,
        django_permission="event_registrants.manage_events",
        studio=AdapterMetadata(
            route="studio:event-livestream-rehearsal-finish",
            method="POST",
            operation_id="events.livestream.rehearsals.finish.html",
        ),
        admin_api=AdapterMetadata(
            route=f"{REHEARSAL_ROUTE}/{{rehearsal_id}}/finish",
            method="POST",
            operation_id="events.livestream.rehearsals.finish",
            scopes=("events.livestream.rehearsals.finish",),
            result_schema="LivestreamRehearsalResponse",
            rate_class="write",
            rate_cost=1,
        ),
        idempotency=IdempotencyPolicy.OPTIONAL,
        concurrency=ConcurrencyPolicy.NONE,
        audit_action="events.livestream.rehearsal.finished",
        redacted_fields=_REDACTED,
        test_factory=_rehearsal_factory,
        function_policy=staff_or_active_principal,
    ),
    Capability(
        key="events.livestream.rehearsals.cleanup",
        description="Delete a rehearsal's local row only; the provider replay is kept",
        service_kind=ServiceKind.COMMAND,
        service=_rehearsal_cleanup_service,
        django_permission="event_registrants.manage_events",
        studio=AdapterMetadata(
            route="studio:event-livestream-rehearsal-cleanup",
            method="POST",
            operation_id="events.livestream.rehearsals.cleanup.html",
        ),
        admin_api=AdapterMetadata(
            route=f"{REHEARSAL_ROUTE}/{{rehearsal_id}}/cleanup",
            method="POST",
            operation_id="events.livestream.rehearsals.cleanup",
            scopes=("events.livestream.rehearsals.cleanup",),
            result_schema="LivestreamRehearsalCleanupResponse",
            rate_class="write",
            rate_cost=1,
        ),
        idempotency=IdempotencyPolicy.OPTIONAL,
        concurrency=ConcurrencyPolicy.NONE,
        audit_action="events.livestream.rehearsal.cleaned_up",
        redacted_fields=_REDACTED,
        test_factory=_rehearsal_factory,
        function_policy=staff_or_active_principal,
    ),
)
