"""Management capabilities for event registration totals."""

from __future__ import annotations

from core.capabilities import (
    AdapterMetadata,
    Capability,
    ConcurrencyPolicy,
    IdempotencyPolicy,
    ServiceKind,
    staff_or_active_principal,
)
from events.registration_totals_admin import event_registration_totals

EVENT_REGISTRATION_TOTALS = Capability(
    key="events.registrations.totals",
    description="Event registration totals with site counts and raw per-status counts",
    service_kind=ServiceKind.QUERY,
    service=event_registration_totals,
    django_permission="event_registrants.view_event_admin",
    studio=AdapterMetadata(
        route="studio:event-registration-totals",
        method="GET",
        operation_id="events.registrations.totals.html",
        test_only=True,
    ),
    admin_api=AdapterMetadata(
        route="/api/v1/admin/events/registrations/totals",
        method="GET",
        operation_id="admin.events.registrations.totals",
        scopes=("events.registrations.totals",),
        result_schema="EventRegistrationTotalsResponse",
        rate_class="read",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.NONE,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="events.registrations.totals",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: {
        "events": [],
        "totals": {"events": 0, "site_total": 0, "no_dedup_total": 0, "all_status_total": 0},
        "top": None,
        "published_only": False,
    },
    function_policy=staff_or_active_principal,
)

EVENT_REGISTRATION_TOTALS_CAPABILITIES = (EVENT_REGISTRATION_TOTALS,)
