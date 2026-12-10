"""Management capabilities for a course family's self-paced cohort (``dtc courses self-paced``)."""

from __future__ import annotations

from core.capabilities import (
    AdapterMetadata,
    Capability,
    ConcurrencyPolicy,
    IdempotencyPolicy,
    ServiceKind,
)
from courses.services.self_paced_admin import open_self_paced, read_self_paced

_EMPTY_RESULT: dict[str, object] = {
    "course": "",
    "course_title": "",
    "self_paced_cohort": None,
    "campaign": None,
    "self_paced_only": False,
    "changes": [],
}

COURSE_SELF_PACED_READ = Capability(
    key="courses.self_paced.read",
    description="Read a course family's self-paced cohort and registration campaign",
    service_kind=ServiceKind.QUERY,
    service=read_self_paced,
    django_permission="courses.read_course_launch",
    studio=AdapterMetadata(
        route="studio:course-self-paced",
        method="GET",
        operation_id="courses.self_paced.read.html",
    ),
    admin_api=AdapterMetadata(
        route="/api/v1/admin/courses/{slug}/self-paced",
        method="GET",
        operation_id="admin.courses.self_paced.read",
        scopes=("courses.self_paced.read",),
        result_schema="CourseSelfPacedResponse",
        rate_class="read",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.NONE,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.self_paced.read",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: dict(_EMPTY_RESULT),
)

COURSE_SELF_PACED_OPEN = Capability(
    key="courses.self_paced.open",
    description=(
        "Create or reopen a course family's self-paced cohort and give the family "
        "a registration campaign when it has none"
    ),
    service_kind=ServiceKind.COMMAND,
    service=open_self_paced,
    django_permission="courses.manage_course_launch",
    studio=AdapterMetadata(
        route="studio:course-self-paced-open",
        method="POST",
        operation_id="courses.self_paced.open.html",
        writable_fields=("self_paced_only",),
    ),
    admin_api=AdapterMetadata(
        route="/api/v1/admin/courses/{slug}/self-paced",
        method="POST",
        operation_id="admin.courses.self_paced.open",
        scopes=("courses.self_paced.open",),
        request_schema="CourseSelfPacedRequest",
        result_schema="CourseSelfPacedResponse",
        writable_fields=("self_paced_only",),
        rate_class="write",
        rate_cost=2,
    ),
    idempotency=IdempotencyPolicy.OPTIONAL,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.self_paced.open",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: dict(_EMPTY_RESULT),
)

COURSE_SELF_PACED_CAPABILITIES = (COURSE_SELF_PACED_READ, COURSE_SELF_PACED_OPEN)
