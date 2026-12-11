"""Management capabilities for course registration totals."""

from __future__ import annotations

from core.capabilities import (
    AdapterMetadata,
    Capability,
    ConcurrencyPolicy,
    IdempotencyPolicy,
    ServiceKind,
)
from courses.services.registration_totals_admin import course_registration_totals

COURSE_REGISTRATION_TOTALS = Capability(
    key="courses.registrations.totals",
    description="Course registration totals grouped by cohort (admin read)",
    service_kind=ServiceKind.QUERY,
    service=course_registration_totals,
    django_permission="courses.view_course",
    studio=AdapterMetadata(
        route="studio:course-registration-totals",
        method="GET",
        operation_id="courses.registrations.totals.html",
        test_only=True,
    ),
    admin_api=AdapterMetadata(
        route="/api/v1/admin/courses/registrations/totals",
        method="GET",
        operation_id="admin.courses.registrations.totals",
        scopes=("courses.registrations.totals",),
        result_schema="CourseRegistrationTotalsResponse",
        rate_class="read",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.NONE,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.registrations.totals",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: {
        "family": None,
        "cohorts": [],
        "null_cohort": None,
        "totals": {
            "rows": 0,
            "email_confirmed": {"true": 0, "false": 0},
            "status": {"pending": 0, "approved": 0, "rejected": 0},
            "baseline_count": 0,
            "excluded_pre_cutover_rows": 0,
            "site_total": 0,
            "rows_excluding_null_cohort": 0,
            "site_total_excluding_null_cohort": 0,
        },
    },
)

COURSE_REGISTRATION_TOTALS_CAPABILITIES = (COURSE_REGISTRATION_TOTALS,)
