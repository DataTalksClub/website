"""Body-only, scoped operator endpoints for website privacy requests."""

from base64 import b64decode
from datetime import datetime
from hashlib import sha256
from uuid import UUID

from django.db import DatabaseError
from django.http import HttpRequest, JsonResponse
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables

from accounts.privacy_capabilities import (
    ERASURE_APPLY,
    ERASURE_DELIVERY,
    ERASURE_EXPORT,
    ERASURE_INSPECT,
)
from accounts.services.erasure_download import (
    HEX_DIGEST,
    MAX_CHUNK_BYTES,
    DeliveryError,
    case_status,
    store_chunk,
)
from accounts.services.privacy_erasure import ErasureError, exact_email
from core.audit import AuditWriteContext
from core.idempotency import IdempotencyConflict, IdempotencyInProgress, execute_idempotent
from management_auth.policies import require_high_risk_policy
from management_auth.services import lock_actor_authority

from .dispatch import admin_capability
from .errors import APIError, permission_denied
from .json_input import parse_json_object
from .views import _enforce_fields, _idempotency_key, _idempotency_scope


def _context(request: HttpRequest) -> AuditWriteContext:
    principal = request.api_identity.principal  # type: ignore[attr-defined]
    return AuditWriteContext(
        actor_id=principal.user_id,
        api_principal_id=principal.id,
        actor_ref=f"api_principal:{principal.id}",
    )


def _response(data: dict) -> JsonResponse:
    response = JsonResponse(data)
    response["Cache-Control"] = "private, no-store"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


@admin_capability(ERASURE_INSPECT)
def erasure_inspect(request: HttpRequest) -> JsonResponse:
    payload = parse_json_object(request)
    _enforce_fields(request, payload, required=frozenset({"email", "mode"}))
    if payload["mode"] not in ("preview", "verify"):
        raise APIError(400, "invalid_mode", "Choose preview or verify.")
    capability = request.management_capability  # type: ignore[attr-defined]
    try:
        result = capability.service(
            email=exact_email(payload["email"]),
            verify=payload["mode"] == "verify",
            context=_context(request),
        )
    except ErasureError as error:
        raise APIError(error.status, error.code, str(error)) from None
    except DatabaseError:
        # Database exception details can contain the address or row values.
        raise APIError(
            503, "erasure_database_error", "Website records could not be checked."
        ) from None
    return _response(result)


@admin_capability(ERASURE_EXPORT)
def erasure_export(request: HttpRequest) -> JsonResponse:
    payload = parse_json_object(request)
    _enforce_fields(request, payload, required=frozenset({"email"}))
    capability = request.management_capability  # type: ignore[attr-defined]
    try:
        result = capability.service(email=exact_email(payload["email"]), context=_context(request))
    except ErasureError as error:
        raise APIError(error.status, error.code, str(error)) from None
    except DatabaseError:
        raise APIError(
            503, "erasure_database_error", "Website records could not be exported."
        ) from None
    return _response(result)


@admin_capability(ERASURE_APPLY)
def erasure_apply(request: HttpRequest) -> JsonResponse:
    payload = parse_json_object(request)
    _enforce_fields(
        request,
        payload,
        required=frozenset({"email", "preview_token", "export_token", "confirmed"}),
        optional=frozenset({"certificates_handled"}),
    )
    capability = request.management_capability  # type: ignore[attr-defined]
    identity = request.api_identity  # type: ignore[attr-defined]
    if not require_high_risk_policy(capability.high_risk_policy).authorize(
        confirmed=payload["confirmed"]
    ):
        raise APIError(403, "confirmation_required", "Confirm the erasure explicitly.")
    token = payload["preview_token"]
    export_token = payload["export_token"]
    certificates_handled = payload.get("certificates_handled", False)
    if (
        not isinstance(token, str)
        or not 1 <= len(token) <= 256
        or not token.isascii()
        or not isinstance(export_token, str)
        or not 1 <= len(export_token) <= 1024
        or not export_token.isascii()
        or not isinstance(certificates_handled, bool)
    ):
        raise APIError(400, "invalid_fields", "The request fields are invalid.")

    def command() -> dict:
        lock_actor_authority(
            identity.principal,
            permission=capability.django_permission,
            using="default",
            actor_credential=identity.credential,
            actor_capability=capability,
        )
        return capability.service(
            email=email,
            preview_token=token,
            export_token=export_token,
            certificates_handled=certificates_handled,
            context=_context(request),
        )

    try:
        email = exact_email(payload["email"])
        # Fence replays to the same address without storing it or the token.
        result = execute_idempotent(
            scope=_idempotency_scope(request, capability),
            key=_idempotency_key(request),
            request={
                "preview": sha256(token.encode()).hexdigest(),
                "export": sha256(export_token.encode()).hexdigest(),
                "subject": salted_hmac(
                    "dtc.privacy.erasure.replay", email, algorithm="sha256"
                ).hexdigest(),
                "certificates_handled": certificates_handled,
            },
            command=command,
        )
    except ErasureError as error:
        raise APIError(error.status, error.code, str(error)) from None
    except PermissionError:
        raise permission_denied() from None
    except (IdempotencyConflict, IdempotencyInProgress):
        raise APIError(409, "idempotency_conflict", "This request key is already in use.") from None
    except DatabaseError:
        raise APIError(
            503, "erasure_database_error", "Website records could not be erased."
        ) from None
    return _response({**result.value, "replayed": result.replayed})


@admin_capability(ERASURE_DELIVERY)
@sensitive_variables("payload", "sealed_file")
def erasure_delivery(request: HttpRequest) -> JsonResponse:
    payload = parse_json_object(request, max_bytes=2 * MAX_CHUNK_BYTES)
    operation = payload.get("operation")
    required = {"case_id", "operation"}
    if operation == "store":
        required.update(
            ("token_digest", "expires_at", "sealed_file", "offset", "sealed_size", "file_digest")
        )
    _enforce_fields(request, payload, required=frozenset(required))
    try:
        # Case references are opaque identifiers. They never enter a public route.
        case_id = UUID(payload["case_id"])
        if operation == "store":
            digest = payload["token_digest"]
            file_digest = payload["file_digest"]
            if not all(
                isinstance(value, str) and HEX_DIGEST.fullmatch(value)
                for value in (digest, file_digest)
            ):
                raise ValueError
            expires_at = datetime.fromisoformat(payload["expires_at"])
            sealed_file = b64decode(payload["sealed_file"], validate=True)
            offset, sealed_size = payload["offset"], payload["sealed_size"]
            if expires_at.tzinfo is None or type(offset) is not int or type(sealed_size) is not int:
                raise ValueError
            case = store_chunk(
                case_id,
                digest,
                expires_at,
                sealed_file,
                offset=offset,
                sealed_size=sealed_size,
                file_digest=file_digest,
            )
            return _response(
                {
                    "file_digest": case.file_digest,
                    "expires_at": case.expires_at,
                    "ready": case.uploaded_at is not None,
                }
            )
        if operation not in ("status", "expire"):
            raise ValueError
        record = case_status(case_id, expire=operation == "expire")
        if record is None:
            raise APIError(404, "case_file_missing", "The private case file does not exist.")
        return _response(record)
    except (AttributeError, TypeError, ValueError, OverflowError):
        raise APIError(400, "invalid_fields", "The request fields are invalid.") from None
    except DeliveryError as error:
        raise APIError(409, str(error), "The private case file could not be stored.") from None
    except DatabaseError:
        raise APIError(
            503, "case_file_unavailable", "The private case file is unavailable."
        ) from None
