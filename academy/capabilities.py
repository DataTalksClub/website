"""Management capabilities for the Academy report DataOps reads."""

from __future__ import annotations

from core.capabilities import (
    AdapterMetadata,
    Capability,
    ConcurrencyPolicy,
    IdempotencyPolicy,
    ServiceKind,
)

from .report import academy_report

ACADEMY_REPORT = Capability(
    key="academy.report",
    description="Academy page-view counters and signup counts (admin read, aggregates only)",
    service_kind=ServiceKind.QUERY,
    service=academy_report,
    django_permission="courses.view_course",
    studio=AdapterMetadata(
        route="studio:academy-report",
        method="GET",
        operation_id="academy.report.html",
        test_only=True,
    ),
    admin_api=AdapterMetadata(
        route="/api/v1/admin/academy/report",
        method="GET",
        operation_id="admin.academy.report",
        scopes=("academy.report",),
        result_schema="AcademyReportResponse",
        rate_class="read",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.NONE,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="academy.report",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: {"pageviews": [], "signups": []},
)

ACADEMY_CAPABILITIES = (ACADEMY_REPORT,)
