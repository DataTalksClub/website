"""Management capability for site-wide testimonials (``courses.Testimonial``)."""

from __future__ import annotations

from core.capabilities import (
    AdapterMetadata,
    Capability,
    ConcurrencyPolicy,
    IdempotencyPolicy,
    ServiceKind,
)
from courses.services.testimonials_admin import WRITABLE_FIELDS, set_site_testimonial

SITE_TESTIMONIAL_SET = Capability(
    key="site.testimonials.write",
    description="Add or edit one homepage or tour testimonial",
    service_kind=ServiceKind.COMMAND,
    service=set_site_testimonial,
    django_permission="courses.change_testimonial",
    studio=AdapterMetadata(
        route="studio:testimonial-set",
        method="POST",
        operation_id="site.testimonials.write.html",
        writable_fields=WRITABLE_FIELDS,
    ),
    admin_api=AdapterMetadata(
        route="/api/v1/admin/testimonials/set",
        method="POST",
        operation_id="admin.testimonials.write",
        scopes=("site.testimonials.write",),
        request_schema="TestimonialSetRequest",
        result_schema="TestimonialSetResponse",
        writable_fields=WRITABLE_FIELDS,
        rate_class="write",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.OPTIONAL,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="site.testimonials.updated",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: {"testimonial": {}, "created": False, "changed": False},
)

TESTIMONIAL_CAPABILITIES = (SITE_TESTIMONIAL_SET,)
