"""Management API capability declarations for website erasure."""

from core.capabilities import (
    AdapterMetadata,
    Capability,
    ConcurrencyPolicy,
    IdempotencyPolicy,
    ServiceKind,
)
from management_auth.policies import CREDENTIAL_CONFIRMATION_POLICY

from .services.erasure_download import case_status
from .services.privacy_erasure import apply_erasure, inspect_erasure
from .services.privacy_export import export_recipient

ERASURE_PERMISSION = "accounts.erase_website_records"
ERASURE_INSPECT = "privacy.erasure.inspect"
ERASURE_APPLY = "privacy.erasure.apply"
ERASURE_EXPORT = "privacy.erasure.export"
ERASURE_DELIVERY = "privacy.erasure.delivery"


def _capability(
    *,
    key,
    route,
    description,
    service,
    fields,
    request_schema,
    result_schema,
    apply=False,
    write=False,
):
    return Capability(
        key=key,
        description=description,
        # Even a read takes POST so the address never reaches the URL.
        service_kind=ServiceKind.COMMAND,
        service=service,
        django_permission=ERASURE_PERMISSION,
        studio=AdapterMetadata(
            route=f"studio:{route}",
            method="POST",
            operation_id=f"{key}.html",
            test_only=True,
        ),
        admin_api=AdapterMetadata(
            route=f"/api/v1/admin/privacy/erasure/{route}",
            method="POST",
            operation_id=f"admin.{key}",
            scopes=(key,),
            writable_fields=fields,
            request_schema=request_schema,
            result_schema=result_schema,
            rate_class="write" if apply or write else "read",
        ),
        idempotency=IdempotencyPolicy.REQUIRED if apply else IdempotencyPolicy.OPTIONAL,
        concurrency=ConcurrencyPolicy.NONE,
        audit_action=key,
        redacted_fields=(
            "authorization",
            "cookie",
            "email",
            "preview_token",
            "export_token",
            "request_body",
            "sealed_file",
            "token_digest",
            "records",
        ),
        test_factory=lambda: {"scope": "website_database"},
        field_policy=lambda principal, field: field in fields,
        high_risk_policy=CREDENTIAL_CONFIRMATION_POLICY if apply else None,
    )


PRIVACY_ERASURE_CAPABILITIES = (
    _capability(
        key=ERASURE_DELIVERY,
        route="delivery",
        description="Store, inspect or expire a private erasure case file",
        service=case_status,
        fields=(
            "case_id",
            "operation",
            "token_digest",
            "expires_at",
            "sealed_file",
            "offset",
            "sealed_size",
            "file_digest",
        ),
        request_schema="PrivacyErasureDelivery",
        result_schema="PrivacyErasureDeliveryRecord",
        write=True,
    ),
    _capability(
        key=ERASURE_INSPECT,
        route="inspect",
        description="Preview or verify an exact address's website records",
        service=inspect_erasure,
        fields=("email", "mode"),
        request_schema="PrivacyErasureInspect",
        result_schema="PrivacyErasureInspection",
    ),
    _capability(
        key=ERASURE_EXPORT,
        route="export",
        description="Export one exact address's approved website records before erasure",
        service=export_recipient,
        fields=("email",),
        request_schema="PrivacyErasureExport",
        result_schema="PrivacyRecipientExport",
    ),
    _capability(
        key=ERASURE_APPLY,
        route="apply",
        description="Erase one address's website records after preview and confirmation",
        service=apply_erasure,
        fields=("email", "preview_token", "export_token", "confirmed", "certificates_handled"),
        request_schema="PrivacyErasureApply",
        result_schema="PrivacyErasureResult",
        apply=True,
    ),
)
