"""Management capabilities for a course family's instructor list."""

from __future__ import annotations

from core.capabilities import (
    AdapterMetadata,
    Capability,
    ConcurrencyPolicy,
    IdempotencyPolicy,
    ServiceKind,
)
from courses.services.instructors_admin import read_course_instructors, set_course_instructors

_EMPTY_RESULT: dict[str, object] = {"course": "", "course_title": "", "instructors": []}

COURSE_INSTRUCTORS_READ = Capability(
    key="courses.instructors.read",
    description="Read a course family's ordered instructor list",
    service_kind=ServiceKind.QUERY,
    service=read_course_instructors,
    django_permission="courses.read_course_launch",
    studio=AdapterMetadata(
        route="studio:course-instructors",
        method="GET",
        operation_id="courses.instructors.read.html",
    ),
    admin_api=AdapterMetadata(
        route="/api/v1/admin/courses/{slug}/instructors",
        method="GET",
        operation_id="admin.courses.instructors.read",
        scopes=("courses.instructors.read",),
        result_schema="CourseInstructorsResponse",
        rate_class="read",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.NONE,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.instructors.read",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: dict(_EMPTY_RESULT),
)

COURSE_INSTRUCTORS_SET = Capability(
    key="courses.instructors.set",
    description="Replace a course family's ordered instructor list",
    service_kind=ServiceKind.COMMAND,
    service=set_course_instructors,
    django_permission="courses.manage_course_launch",
    studio=AdapterMetadata(
        route="studio:course-instructors-set",
        method="POST",
        operation_id="courses.instructors.set.html",
        writable_fields=("instructors",),
    ),
    admin_api=AdapterMetadata(
        route="/api/v1/admin/courses/{slug}/instructors",
        method="PUT",
        operation_id="admin.courses.instructors.set",
        scopes=("courses.instructors.set",),
        request_schema="CourseInstructorsRequest",
        result_schema="CourseInstructorsResponse",
        writable_fields=("instructors",),
        rate_class="write",
        rate_cost=2,
    ),
    idempotency=IdempotencyPolicy.OPTIONAL,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.instructors.set",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: dict(_EMPTY_RESULT),
)

COURSE_INSTRUCTOR_CAPABILITIES = (COURSE_INSTRUCTORS_READ, COURSE_INSTRUCTORS_SET)
