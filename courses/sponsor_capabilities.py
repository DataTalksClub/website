"""Management capabilities for a course family's sponsors (``courses.CourseSponsor``)."""

from __future__ import annotations

from core.capabilities import (
    AdapterMetadata,
    Capability,
    ConcurrencyPolicy,
    IdempotencyPolicy,
    ServiceKind,
)
from courses.services.course_sponsors_admin import read_course_sponsors, set_course_sponsors

COURSE_SPONSORS_READ = Capability(
    key="courses.sponsors.read",
    description="Read a course family's sponsors and their notes",
    service_kind=ServiceKind.QUERY,
    service=read_course_sponsors,
    django_permission="core.read_sponsors",
    studio=AdapterMetadata(
        route="studio:course-sponsors",
        method="GET",
        operation_id="courses.sponsors.read.html",
    ),
    admin_api=AdapterMetadata(
        route="/api/v1/admin/courses/{slug}/sponsors",
        method="GET",
        operation_id="admin.courses.sponsors.read",
        scopes=("courses.sponsors.read",),
        result_schema="CourseSponsorsResponse",
        rate_class="read",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.NONE,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.sponsors.read",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: {"course": "", "course_title": "", "sponsors": []},
)

COURSE_SPONSORS_SET = Capability(
    key="courses.sponsors.write",
    description="Replace a course family's sponsors and their notes",
    service_kind=ServiceKind.COMMAND,
    service=set_course_sponsors,
    django_permission="core.change_sponsors",
    studio=AdapterMetadata(
        route="studio:course-sponsors-set",
        method="POST",
        operation_id="courses.sponsors.write.html",
        writable_fields=("sponsors",),
    ),
    admin_api=AdapterMetadata(
        route="/api/v1/admin/courses/{slug}/sponsors/set",
        method="POST",
        operation_id="admin.courses.sponsors.write",
        scopes=("courses.sponsors.write",),
        request_schema="CourseSponsorsSetRequest",
        result_schema="CourseSponsorsResponse",
        writable_fields=("sponsors",),
        rate_class="write",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.OPTIONAL,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.sponsors.updated",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: {"course": "", "course_title": "", "sponsors": [], "changed": False},
)

COURSE_SPONSOR_CAPABILITIES = (COURSE_SPONSORS_READ, COURSE_SPONSORS_SET)
