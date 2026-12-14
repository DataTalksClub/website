"""Neutral composition root shared by Studio and the management API."""

from __future__ import annotations

from typing import Any

from academy.capabilities import ACADEMY_CAPABILITIES
from accounts.capabilities import OAUTH_PROVIDER_CAPABILITIES
from accounts.privacy_capabilities import PRIVACY_ERASURE_CAPABILITIES
from content.resource_capabilities import RESOURCE_CAPABILITIES
from core.audit_queries import (
    AUDIT_EXPORT_MAX_ROWS,
    audit_field_policy,
    audit_object_policy,
    audit_object_scope,
    browse_audit_events,
    export_audit_events,
    get_audit_event,
)
from core.capabilities import (
    AdapterMetadata,
    Capability,
    CapabilityRegistry,
    ConcurrencyPolicy,
    IdempotencyPolicy,
    ServiceKind,
)
from core.management_health import management_health_factory, read_management_health
from core.navigation import SITE_NAVIGATION_CAPABILITIES
from core.operational_settings_service import OPERATIONAL_SETTING_CAPABILITIES
from core.site_settings import SITE_SETTING_CAPABILITIES
from core.sponsors import SPONSOR_CAPABILITIES
from courses.catalog_capabilities import COURSE_CATALOG_CAPABILITIES, PROJECT_REPO_CAPABILITIES
from courses.certificate_capabilities import CERTIFICATE_TEMPLATE_CAPABILITIES
from courses.certificate_generation_capabilities import CERTIFICATE_GENERATION_CAPABILITIES
from courses.instructor_capabilities import COURSE_INSTRUCTOR_CAPABILITIES
from courses.launch_capabilities import LAUNCH_CAPABILITIES
from courses.peer_review_capabilities import PEER_REVIEW_ADMIN_CAPABILITIES
from courses.project_enrichment_capabilities import PROJECT_ENRICHMENT_CAPABILITIES
from courses.registration_totals_capabilities import COURSE_REGISTRATION_TOTALS_CAPABILITIES
from courses.self_paced_capabilities import COURSE_SELF_PACED_CAPABILITIES
from courses.sponsor_capabilities import COURSE_SPONSOR_CAPABILITIES
from courses.testimonial_capabilities import TESTIMONIAL_CAPABILITIES
from event_livestream.capabilities import LIVESTREAM_CAPABILITIES, LIVESTREAM_REHEARSAL_CAPABILITIES
from event_qna.capabilities import QNA_CAPABILITIES
from events.admin_capabilities import EVENT_ADMIN_CAPABILITIES
from events.capabilities import EVENT_IDENTITY_CAPABILITIES
from events.registration_totals_capabilities import EVENT_REGISTRATION_TOTALS_CAPABILITIES
from management_auth.fixture_capabilities import CREDENTIAL_FIXTURE_CAPABILITIES
from management_auth.policies import (
    HIGH_RISK_FRESH_CONFIRMATION_POLICY,
    resolved_high_risk_policy_keys,
)
from management_auth.runtime_capabilities import CREDENTIAL_RUNTIME_CAPABILITIES
from slack_access.capabilities import SLACK_CAPABILITIES
from slack_access.invite_recovery_capabilities import INVITE_RECOVERY_CAPABILITIES
from slack_access.join_capabilities import MEMBER_JOIN_CAPABILITIES
from slack_access.reconciliation_capabilities import RECONCILIATION_CAPABILITIES


def studio_audit_factory() -> dict[str, Any]:
    return {"capability": "studio.audit.browse"}


def studio_audit_detail_factory() -> dict[str, Any]:
    return {"capability": "studio.audit.detail"}


def studio_audit_export_factory() -> dict[str, Any]:
    return {
        "bounded_rows": AUDIT_EXPORT_MAX_ROWS,
        "capability": "studio.audit.export",
    }


STUDIO_HOME = Capability(
    key="studio.home.read",
    description="View management health and the private Studio workspace shell",
    service_kind=ServiceKind.QUERY,
    service=read_management_health,
    django_permission="core.access_studio",
    studio=AdapterMetadata(
        route="studio:home",
        method="GET",
        operation_id="studio.home.read.html",
    ),
    admin_api=AdapterMetadata(
        route="/api/v1/admin/health",
        method="GET",
        operation_id="admin.health.read",
        scopes=("studio.home.read",),
        result_schema="AdminHealth",
        rate_class="read",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.NONE,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="studio.home.viewed",
    redacted_fields=("authorization", "cookie", "email"),
    test_factory=management_health_factory,
)

STUDIO_AUDIT = Capability(
    key="studio.audit.browse",
    description="Browse immutable redacted audit evidence",
    service_kind=ServiceKind.QUERY,
    service=browse_audit_events,
    django_permission="core.browse_audit",
    studio=AdapterMetadata(
        route="studio:audit-list",
        method="GET",
        operation_id="studio.audit.browse.html",
    ),
    admin_api=AdapterMetadata(
        route="/api/v1/admin/_fixtures/audit-events",
        method="GET",
        operation_id="studio.audit.browse.api",
        test_only=True,
    ),
    idempotency=IdempotencyPolicy.NONE,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="audit.browsed",
    redacted_fields=(
        "authorization",
        "credentials",
        "tokens",
        "cookies",
        "request_body",
        "management_links",
        "email",
    ),
    test_factory=studio_audit_factory,
    object_policy=audit_object_policy,
    object_scope=audit_object_scope,
    field_policy=audit_field_policy,
)

STUDIO_AUDIT_DETAIL = Capability(
    key="studio.audit.detail",
    description="View one immutable redacted audit event",
    service_kind=ServiceKind.QUERY,
    service=get_audit_event,
    django_permission="core.browse_audit",
    studio=AdapterMetadata(
        route="studio:audit-detail",
        method="GET",
        operation_id="studio.audit.detail.html",
    ),
    admin_api=AdapterMetadata(
        route="/api/v1/admin/_fixtures/audit-events/{event_id}",
        method="GET",
        operation_id="studio.audit.detail.api",
        test_only=True,
    ),
    idempotency=IdempotencyPolicy.NONE,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="audit.detail.viewed",
    redacted_fields=STUDIO_AUDIT.redacted_fields,
    test_factory=studio_audit_detail_factory,
    object_policy=audit_object_policy,
    object_scope=audit_object_scope,
    field_policy=audit_field_policy,
)

STUDIO_AUDIT_EXPORT = Capability(
    key="studio.audit.export",
    description="Export a bounded redacted audit snapshot",
    service_kind=ServiceKind.COMMAND,
    service=export_audit_events,
    django_permission="core.export_audit",
    studio=AdapterMetadata(
        route="studio:audit-export",
        method="POST",
        operation_id="studio.audit.export.html",
        writable_fields=("confirmed", "filters", "reason"),
    ),
    admin_api=AdapterMetadata(
        route="/api/v1/admin/_fixtures/audit-events/export",
        method="POST",
        operation_id="studio.audit.export.api",
        test_only=True,
    ),
    idempotency=IdempotencyPolicy.REQUIRED,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="core.audit.exported",
    redacted_fields=STUDIO_AUDIT.redacted_fields,
    test_factory=studio_audit_export_factory,
    object_policy=audit_object_policy,
    object_scope=audit_object_scope,
    field_policy=audit_field_policy,
    high_risk_policy=HIGH_RISK_FRESH_CONFIRMATION_POLICY,
)

CAPABILITY_REGISTRY = CapabilityRegistry(
    (
        *LAUNCH_CAPABILITIES,
        *PEER_REVIEW_ADMIN_CAPABILITIES,
        *COURSE_INSTRUCTOR_CAPABILITIES,
        *COURSE_SELF_PACED_CAPABILITIES,
        *COURSE_SPONSOR_CAPABILITIES,
        *TESTIMONIAL_CAPABILITIES,
        *PROJECT_ENRICHMENT_CAPABILITIES,
        *CERTIFICATE_TEMPLATE_CAPABILITIES,
        *COURSE_CATALOG_CAPABILITIES,
        *COURSE_REGISTRATION_TOTALS_CAPABILITIES,
        *ACADEMY_CAPABILITIES,
        *PROJECT_REPO_CAPABILITIES,
        *RESOURCE_CAPABILITIES,
        *CERTIFICATE_GENERATION_CAPABILITIES,
        STUDIO_HOME,
        STUDIO_AUDIT,
        STUDIO_AUDIT_DETAIL,
        STUDIO_AUDIT_EXPORT,
        *SITE_SETTING_CAPABILITIES,
        *OPERATIONAL_SETTING_CAPABILITIES,
        *OAUTH_PROVIDER_CAPABILITIES,
        *PRIVACY_ERASURE_CAPABILITIES,
        *SITE_NAVIGATION_CAPABILITIES,
        *SPONSOR_CAPABILITIES,
        *CREDENTIAL_RUNTIME_CAPABILITIES,
        *EVENT_IDENTITY_CAPABILITIES,
        *EVENT_ADMIN_CAPABILITIES,
        *EVENT_REGISTRATION_TOTALS_CAPABILITIES,
        *QNA_CAPABILITIES,
        *LIVESTREAM_CAPABILITIES,
        *LIVESTREAM_REHEARSAL_CAPABILITIES,
        *SLACK_CAPABILITIES,
        *MEMBER_JOIN_CAPABILITIES,
        *RECONCILIATION_CAPABILITIES,
        *INVITE_RECOVERY_CAPABILITIES,
        *CREDENTIAL_FIXTURE_CAPABILITIES,
    ),
    resolved_high_risk_policies=resolved_high_risk_policy_keys(),
)
