from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import timedelta

from community_base.kernel.redaction import is_sensitive_text
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q, Subquery
from django.utils import timezone

from accounts.course_operator_scope import is_global_course_operator
from accounts.identity_resolution import identity_state_eligible
from accounts.studio_roles import STUDIO_ACCESS
from core import db_router
from core.audit import AuditWriteContext, record_audit_event
from core.capabilities import Capability
from core.idempotency import JsonObject, JsonValue
from core.models import AuditEvent, RevisionConflict

from .constants import (
    DEFAULT_CREDENTIAL_LIFETIME,
    DEFAULT_ROTATION_OVERLAP,
    DIGEST_ALGORITHM,
    DIGEST_VERSION,
    LAST_USED_WRITE_INTERVAL,
    MAX_CREDENTIAL_LIFETIME,
    MAX_CREDENTIAL_SCOPES,
    MAX_ROTATION_OVERLAP,
    PREFIX_COLLISION_RETRIES,
    SLACK_STAFF_APPROVAL_PERMISSION,
    SLACK_STAFF_APPROVAL_SCOPE,
)
from .idempotency import (
    OneTimeCommandResult,
    execute_one_time_idempotent,
    hash_management_idempotency_key,
)
from .models import APICredential, APIPrincipal
from .tokens import GeneratedToken, encode_secret, generate_token


class CredentialCreationFailed(RuntimeError):
    pass


class CredentialStateConflict(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class IssuedCredential:
    credential: APICredential
    raw_token: str


def credential_state(credential: APICredential, *, now=None) -> str:
    observed_at = now or timezone.now()
    if credential.revoked_at is not None:
        return "revoked"
    if credential.rotated_at is not None:
        return "rotated"
    if credential.expires_at <= observed_at:
        return "expired"
    return "active"


def present_credential(credential: APICredential, *, now=None) -> JsonObject:
    last_used = credential.last_used_at
    return {
        "credential_id": str(credential.id),
        "name": credential.name,
        "principal_id": str(credential.principal_id),
        "principal_label": credential.principal.name,
        "prefix": credential.prefix,
        "scopes": list(credential.scopes),
        "expires_at": credential.expires_at.isoformat(),
        "state": credential_state(credential, now=now),
        "last_used_at": (
            last_used.replace(second=0, microsecond=0).isoformat()
            if last_used is not None
            else None
        ),
        "created_at": credential.created_at.isoformat(),
        "revision": credential.revision,
    }


def manageable_service_principals(actor_principal: APIPrincipal, *, using: str = "default"):
    if actor_principal.kind != APIPrincipal.Kind.HUMAN:
        return APIPrincipal.objects.using(using).none()
    return APIPrincipal.objects.using(using).filter(
        kind=APIPrincipal.Kind.SERVICE,
        is_active=True,
        identity_snapshot="service:development-automation",
    )


def manageable_credentials(actor_principal: APIPrincipal, *, using: str = "default"):
    return (
        APICredential.objects.using(using)
        .select_related("principal")
        .filter(principal__in=manageable_service_principals(actor_principal, using=using))
    )


def list_manageable_credentials(
    query: object,
    *,
    context: object,
    actor_principal: APIPrincipal,
    using: str = "default",
) -> JsonObject:
    del context
    page = int(getattr(query, "page", 1))
    page_size = int(getattr(query, "page_size", 20))
    sort = tuple(getattr(query, "sort", ()))
    filters = dict(getattr(query, "filters", {}))
    if page < 1 or not 1 <= page_size <= 100:
        raise ValueError("credential page is invalid")
    queryset = manageable_credentials(actor_principal, using=using)
    principal_id = filters.get("principal_id")
    if principal_id:
        queryset = queryset.filter(principal_id=principal_id)
    selected_sort = sort or ("-created_at", "-id")
    queryset = queryset.order_by(*selected_sort)
    total = queryset.count()
    start = (page - 1) * page_size
    now = timezone.now()
    safe_items = [present_credential(item, now=now) for item in queryset[start : start + page_size]]
    return {
        "items": safe_items,
        "page": page,
        "page_size": page_size,
        "total_count": total,
    }


def _audit_context(
    principal: APIPrincipal,
    *,
    operation: str,
    idempotency_key: str,
) -> AuditWriteContext:
    key_hash = (
        hash_management_idempotency_key(principal.id, operation, idempotency_key)
        if idempotency_key
        else ""
    )
    return AuditWriteContext(
        actor_id=principal.user_id,
        api_principal_id=principal.id,
        actor_ref=f"api_principal:{principal.id}",
        idempotency_key_hash=key_hash,
    )


def _audit_credential(
    *,
    actor_principal: APIPrincipal,
    credential: APICredential,
    action: str,
    operation: str,
    idempotency_key: str,
    changes: dict,
    using: str,
    extra_metadata: dict | None = None,
) -> None:
    metadata = {
        "credential_id": str(credential.id),
        "principal_id": str(credential.principal_id),
        "prefix": credential.prefix,
        "scopes": list(credential.scopes),
        "expires_at": credential.expires_at.isoformat(),
        "state": credential_state(credential),
        "reason": "completed",
    }
    if extra_metadata:
        metadata.update(extra_metadata)
    record_audit_event(
        action=action,
        target_type="management.credential",
        target_id=credential.id,
        target_label=credential.name,
        outcome=AuditEvent.Outcome.SUCCEEDED,
        context=_audit_context(
            actor_principal,
            operation=operation,
            idempotency_key=idempotency_key,
        ),
        changes=changes,
        metadata=metadata,
        using=using,
    )


def _safe_name(value: str) -> str:
    normalized = value.strip()
    if (
        not normalized
        or len(normalized) > 120
        or any(ord(character) < 32 for character in normalized)
        or is_sensitive_text(normalized)
    ):
        raise ValueError("name must be safe bounded text")
    return normalized


def _safe_snapshot(value: str) -> str:
    normalized = value.strip()
    if (
        not normalized
        or len(normalized) > 128
        or any(ord(character) < 32 for character in normalized)
        or is_sensitive_text(normalized)
    ):
        raise ValueError("identity snapshot must be safe bounded text")
    return normalized


def create_principal(
    *,
    kind: str,
    name: str,
    identity_snapshot: str,
    user=None,
    created_by=None,
    permissions: Iterable[Permission] = (),
    using: str = "default",
) -> APIPrincipal:
    if kind not in APIPrincipal.Kind.values:
        raise ValueError("principal kind is invalid")
    if (kind == APIPrincipal.Kind.HUMAN) != (user is not None):
        raise ValueError("human principals require one user and service principals require none")
    with transaction.atomic(using=using):
        principal = APIPrincipal.objects.using(using).create(
            kind=kind,
            name=_safe_name(name),
            identity_snapshot=_safe_snapshot(identity_snapshot),
            user=user,
            created_by=created_by,
        )
        principal.permissions.set(tuple(permissions))
        return principal


def set_principal_active(
    *,
    principal_id: uuid.UUID,
    is_active: bool,
    expected_revision: int,
    using: str = "default",
) -> APIPrincipal:
    with transaction.atomic(using=using):
        principal = APIPrincipal.objects.using(using).get(pk=principal_id)
        if principal.revision != expected_revision:
            raise RevisionConflict(expected=expected_revision, actual=principal.revision)
        principal.is_active = is_active
        principal.revision += 1
        principal.save(using=using, update_fields=("is_active", "revision", "updated_at"))
    return principal


def replace_principal_permissions(
    *,
    principal_id: uuid.UUID,
    permissions: Iterable[Permission],
    expected_revision: int,
    using: str = "default",
) -> APIPrincipal:
    with transaction.atomic(using=using):
        principal = APIPrincipal.objects.using(using).get(pk=principal_id)
        if principal.revision != expected_revision:
            raise RevisionConflict(expected=expected_revision, actual=principal.revision)
        principal.revision += 1
        principal.save(using=using, update_fields=("revision", "updated_at"))
        principal.permissions.set(tuple(permissions))
    return principal


def credential_permission_expression(
    permission: str,
    *,
    using: str = "default",
) -> Exists | None:
    """Check the principal grant and linked-user grant in one SELECT."""

    try:
        app_label, codename = permission.split(".", 1)
    except ValueError:
        return None
    user_model = get_user_model()
    principal_perm_through = APIPrincipal.permissions.through
    user_perm_through = user_model.user_permissions.through
    user_group_through = user_model.groups.through
    user_fk_name = user_model._meta.get_field("user_permissions").m2m_field_name()
    group_user_fk_name = user_model._meta.get_field("groups").m2m_field_name()

    perm_id = Subquery(
        Permission.objects.using(using)
        .filter(content_type__app_label=app_label, codename=codename)
        .order_by()
        .values("pk")[:1]
    )
    # Both linked-user checks refer to the permission ID of the principal
    # grant. Resolve the app label and codename only once.
    user_direct_grant = Exists(
        user_perm_through.objects.using(using).filter(
            **{
                f"{user_fk_name}_id": OuterRef("apiprincipal__user_id"),
                "permission_id": OuterRef("permission_id"),
            }
        )
    )
    user_group_grant = Exists(
        user_group_through.objects.using(using).filter(
            **{
                f"{group_user_fk_name}_id": OuterRef("apiprincipal__user_id"),
                "group__permissions": OuterRef("permission_id"),
            }
        )
    )
    return Exists(
        principal_perm_through.objects.using(using)
        .filter(apiprincipal_id=OuterRef("principal_id"), permission_id=perm_id)
        .filter(
            Q(apiprincipal__kind=APIPrincipal.Kind.SERVICE) | user_direct_grant | user_group_grant
        )
    )


def principal_has_permission(principal: APIPrincipal, permission: str) -> bool:
    try:
        app_label, codename = permission.split(".", 1)
    except ValueError:
        return False
    if principal.kind == APIPrincipal.Kind.SERVICE:
        if principal.user_id is not None:
            return False
        user = None
    else:
        user = principal.user
        if (
            user is None
            or not user.is_active
            # Quarantined linked users fail the capability policy like disabled
            # ones (audit BE-08).
            or not identity_state_eligible(user)
        ):
            return False

    state_db = principal._state.db
    using = state_db if state_db and state_db != "replica" else "default"

    perm_id = Subquery(
        Permission.objects.using(using)
        .filter(content_type__app_label=app_label, codename=codename)
        .order_by()
        .values("pk")[:1]
    )
    principal_perm_through = APIPrincipal.permissions.through
    queryset = principal_perm_through.objects.using(using).filter(
        apiprincipal_id=principal.pk,
        permission_id=perm_id,
    )
    if principal.kind != APIPrincipal.Kind.SERVICE:
        assert user is not None
        user_model = get_user_model()
        user_perm_through = user_model.user_permissions.through
        user_group_through = user_model.groups.through
        group_perm_through = Group.permissions.through
        user_fk_name = user_model._meta.get_field("user_permissions").m2m_field_name()
        group_user_fk_name = user_model._meta.get_field("groups").m2m_field_name()
        user_direct = Exists(
            user_perm_through.objects.using(using).filter(
                **{
                    f"{user_fk_name}_id": user.pk,
                    "permission_id": OuterRef("permission_id"),
                }
            )
        )
        user_group = Exists(
            group_perm_through.objects.using(using).filter(
                permission_id=OuterRef("permission_id"),
                group_id__in=user_group_through.objects.using(using)
                .filter(**{f"{group_user_fk_name}_id": user.pk})
                .values("group_id"),
            )
        )
        queryset = queryset.filter(user_direct | user_group)
    return queryset.exists()


def _reload_linked_user(principal: APIPrincipal, *, using: str) -> None:
    """Recheck current human account state before a credential effect."""

    if principal.user_id is None:
        return
    principal.user = get_user_model().objects.using(using).get(pk=principal.user_id)


def lock_actor_authority(
    actor_principal: APIPrincipal,
    *,
    permission: str,
    using: str,
    actor_credential: APICredential | None = None,
    actor_capability: Capability | None = None,
) -> APIPrincipal:
    """Fence current actor authority in the same transaction as the effect.

    Studio calls authenticate with a session and therefore have no API
    credential to fence. Admin API calls must provide both the exact
    authenticated credential and capability so their mutable authority is
    locked and rechecked immediately before any effect.
    """

    if (actor_credential is None) != (actor_capability is None):
        raise PermissionError("actor credential authority is incomplete")

    try:
        actor = APIPrincipal.objects.using(using).select_related("user").get(pk=actor_principal.pk)
        _reload_linked_user(actor, using=using)
    except (APIPrincipal.DoesNotExist, get_user_model().DoesNotExist) as error:
        raise PermissionError("actor authority is unavailable") from error
    if not actor.is_active or not principal_has_permission(actor, permission):
        raise PermissionError("actor authority was denied")

    if actor_credential is not None and actor_capability is not None:
        from management_registry import CAPABILITY_REGISTRY

        capability = CAPABILITY_REGISTRY.get(actor_capability.key)
        if capability is None:
            raise PermissionError("actor capability authority is unavailable")
        try:
            credential = APICredential.objects.using(using).get(pk=actor_credential.pk)
        except APICredential.DoesNotExist as error:
            raise PermissionError("actor credential authority is unavailable") from error
        now = timezone.now()
        rotated_out = credential.rotated_at is not None and (
            credential.overlap_expires_at is None or credential.overlap_expires_at <= now
        )
        if (
            credential.principal_id != actor.id
            or credential.digest_algorithm != DIGEST_ALGORITHM
            or credential.digest_version != DIGEST_VERSION
            or credential.expires_at <= now
            or credential.revoked_at is not None
            or rotated_out
            or capability.django_permission != permission
            or capability.key not in credential.scopes
        ):
            raise PermissionError("actor credential authority was denied")
        if capability.function_policy is not None:
            try:
                allowed = capability.function_policy(actor, credential) is True
            except Exception as error:
                raise PermissionError("actor function policy was denied") from error
            if not allowed:
                raise PermissionError("actor function policy was denied")
    return actor


COMPATIBILITY_COURSE_OPERATIONS_SCOPE = "compatibility.course_operations"
#: Scopes for bearer endpoints outside the capability registry. The Dapier Slack
#: join callback (``slack_access.join_views``) is one: a service credential only.
SLACK_MEMBER_JOINS_INGEST_SCOPE = "slack.member_joins.ingest"
SLACK_DIRECT_ADDITIONS_INGEST_SCOPE = "slack.direct_additions.ingest"
COMPATIBILITY_SCOPE_PERMISSIONS: dict[str, str] = {
    COMPATIBILITY_COURSE_OPERATIONS_SCOPE: STUDIO_ACCESS,
    SLACK_MEMBER_JOINS_INGEST_SCOPE: "slack_access.ingest_member_joins",
    SLACK_DIRECT_ADDITIONS_INGEST_SCOPE: "slack_access.ingest_direct_additions",
    SLACK_STAFF_APPROVAL_SCOPE: SLACK_STAFF_APPROVAL_PERMISSION,
}


def is_known_scope(scope: str) -> bool:
    from management_registry import CAPABILITY_REGISTRY

    return CAPABILITY_REGISTRY.get(scope) is not None or scope in COMPATIBILITY_SCOPE_PERMISSIONS


def principal_can_hold_scope(principal: APIPrincipal, scope: str) -> bool:
    from management_registry import CAPABILITY_REGISTRY

    capability = CAPABILITY_REGISTRY.get(scope)
    if capability is not None:
        return principal_has_permission(principal, capability.django_permission)
    compatibility_permission = COMPATIBILITY_SCOPE_PERMISSIONS.get(scope)
    if compatibility_permission is None:
        return False
    if scope == SLACK_STAFF_APPROVAL_SCOPE:
        return principal.kind == APIPrincipal.Kind.HUMAN and principal_has_permission(
            principal, compatibility_permission
        )
    if principal.kind == APIPrincipal.Kind.SERVICE:
        return principal_has_permission(principal, compatibility_permission)
    if scope in {SLACK_MEMBER_JOINS_INGEST_SCOPE, SLACK_DIRECT_ADDITIONS_INGEST_SCOPE}:
        return False
    return (
        principal.user is not None
        and is_global_course_operator(principal.user)
        and principal_has_permission(principal, compatibility_permission)
    )


def normalize_scopes(scopes: Iterable[str], *, principal: APIPrincipal) -> tuple[str, ...]:
    normalized: set[str] = set()
    for value in scopes:
        if not isinstance(value, str) or not value or len(value) > 128:
            raise ValueError("credential scope is invalid")
        if not is_known_scope(value):
            raise ValueError("credential scope is unknown")
        if not principal_can_hold_scope(principal, value):
            raise PermissionError("credential scope exceeds principal authority")
        normalized.add(value)
    if not normalized or len(normalized) > MAX_CREDENTIAL_SCOPES:
        raise ValueError("credentials require between 1 and 64 scopes")
    return tuple(sorted(normalized))


def _validate_expiry(now, expires_at):
    selected = expires_at or now + DEFAULT_CREDENTIAL_LIFETIME
    if selected <= now or selected > now + MAX_CREDENTIAL_LIFETIME:
        raise ValueError("credential expiry must be within 90 days")
    return selected


def _validate_overlap(overlap: timedelta) -> timedelta:
    if overlap < DEFAULT_ROTATION_OVERLAP or overlap > MAX_ROTATION_OVERLAP:
        raise ValueError("rotation overlap must be between zero and one hour")
    return overlap


def _insert_generated_credential(
    *,
    principal: APIPrincipal,
    name: str,
    scopes: tuple[str, ...],
    expires_at,
    created_by,
    predecessor: APICredential | None,
    token_factory: Callable[[], GeneratedToken],
    using: str,
) -> IssuedCredential:
    for _attempt in range(PREFIX_COLLISION_RETRIES):
        generated = token_factory()
        try:
            with transaction.atomic(using=using):
                credential = APICredential.objects.using(using).create(
                    principal=principal,
                    name=name,
                    prefix=generated.prefix,
                    secret_digest=encode_secret(generated.secret),
                    digest_algorithm=DIGEST_ALGORITHM,
                    digest_version=DIGEST_VERSION,
                    scopes=list(scopes),
                    expires_at=expires_at,
                    predecessor=predecessor,
                    created_by=created_by,
                )
            return IssuedCredential(credential=credential, raw_token=generated.raw)
        except IntegrityError:
            if APICredential.objects.using(using).filter(prefix=generated.prefix).exists():
                continue
            raise
    raise CredentialCreationFailed("credential prefix allocation failed")


def _response(issued: IssuedCredential) -> OneTimeCommandResult:
    credential = issued.credential
    credential.principal = APIPrincipal.objects.get(pk=credential.principal_id)
    safe = present_credential(credential)
    return OneTimeCommandResult(
        response={**safe, "token": issued.raw_token},
        safe_result=safe,
    )


def issue_credential_once(
    *,
    actor_principal: APIPrincipal,
    target_principal_id: uuid.UUID,
    name: str,
    scopes: Iterable[str],
    idempotency_key: str,
    actor_permission: str,
    actor_credential: APICredential | None = None,
    actor_capability: Capability | None = None,
    expires_at=None,
    created_by=None,
    token_factory: Callable[[], GeneratedToken] = generate_token,
    using: str = "default",
) -> OneTimeCommandResult:
    now = timezone.now()
    selected_name = _safe_name(name)
    requested_scopes = tuple(scopes)
    request_scopes: list[JsonValue] = list(sorted(requested_scopes))
    request: JsonObject = {
        "target_principal_id": str(target_principal_id),
        "name": selected_name,
        "scopes": request_scopes,
        "expires_at": expires_at.isoformat() if expires_at is not None else None,
    }

    def command() -> OneTimeCommandResult:
        actor = lock_actor_authority(
            actor_principal,
            permission=actor_permission,
            using=using,
            actor_credential=actor_credential,
            actor_capability=actor_capability,
        )
        target = APIPrincipal.objects.using(using).get(pk=target_principal_id)
        _reload_linked_user(target, using=using)
        if not target.is_active:
            raise CredentialStateConflict("target principal is inactive")
        normalized_scopes = normalize_scopes(requested_scopes, principal=target)
        issued = _insert_generated_credential(
            principal=target,
            name=selected_name,
            scopes=normalized_scopes,
            expires_at=_validate_expiry(now, expires_at),
            created_by=created_by,
            predecessor=None,
            token_factory=token_factory,
            using=using,
        )
        _audit_credential(
            actor_principal=actor,
            credential=issued.credential,
            action="management.credential.created",
            operation="management.credential.create",
            idempotency_key=idempotency_key,
            changes={"created": True},
            using=using,
        )
        return _response(issued)

    return execute_one_time_idempotent(
        principal=actor_principal,
        operation="management.credential.create",
        key=idempotency_key,
        request=request,
        command=command,
        using=using,
    )


def rotate_credential_once(
    *,
    actor_principal: APIPrincipal,
    credential_id: uuid.UUID,
    expected_revision: int,
    idempotency_key: str,
    actor_permission: str,
    actor_credential: APICredential | None = None,
    actor_capability: Capability | None = None,
    overlap: timedelta = DEFAULT_ROTATION_OVERLAP,
    expires_at=None,
    created_by=None,
    token_factory: Callable[[], GeneratedToken] = generate_token,
    using: str = "default",
) -> OneTimeCommandResult:
    selected_overlap = _validate_overlap(overlap)
    request = {
        "credential_id": str(credential_id),
        "expected_revision": expected_revision,
        "overlap_seconds": int(selected_overlap.total_seconds()),
        "expires_at": expires_at.isoformat() if expires_at is not None else None,
    }

    def command() -> OneTimeCommandResult:
        now = timezone.now()
        actor = lock_actor_authority(
            actor_principal,
            permission=actor_permission,
            using=using,
            actor_credential=actor_credential,
            actor_capability=actor_capability,
        )
        credential = (
            APICredential.objects.using(using).select_related("principal").get(pk=credential_id)
        )
        _reload_linked_user(credential.principal, using=using)
        if credential.revision != expected_revision:
            raise RevisionConflict(expected=expected_revision, actual=credential.revision)
        if credential.revoked_at is not None or credential.rotated_at is not None:
            raise CredentialStateConflict("credential cannot be rotated")
        if not credential.principal.is_active:
            raise CredentialStateConflict("target principal is inactive")
        current_scopes = normalize_scopes(credential.scopes, principal=credential.principal)
        successor = _insert_generated_credential(
            principal=credential.principal,
            name=credential.name,
            scopes=current_scopes,
            expires_at=_validate_expiry(now, expires_at),
            created_by=created_by,
            predecessor=credential,
            token_factory=token_factory,
            using=using,
        )
        credential.rotated_at = now
        credential.overlap_expires_at = now + selected_overlap
        credential.revision += 1
        credential.save(
            using=using,
            update_fields=("rotated_at", "overlap_expires_at", "revision", "updated_at"),
        )
        _audit_credential(
            actor_principal=actor,
            credential=successor.credential,
            action="management.credential.rotated",
            operation="management.credential.rotate",
            idempotency_key=idempotency_key,
            changes={
                "predecessor_id": str(credential.id),
                "overlap_seconds": int(selected_overlap.total_seconds()),
            },
            using=using,
        )
        return _response(successor)

    return execute_one_time_idempotent(
        principal=actor_principal,
        operation="management.credential.rotate",
        key=idempotency_key,
        request=request,
        command=command,
        using=using,
    )


def revoke_credential(
    *,
    actor_principal: APIPrincipal,
    credential_id: uuid.UUID,
    expected_revision: int,
    actor_permission: str,
    idempotency_key: str = "",
    actor_credential: APICredential | None = None,
    actor_capability: Capability | None = None,
    using: str = "default",
) -> APICredential:
    with transaction.atomic(using=using):
        actor = lock_actor_authority(
            actor_principal,
            permission=actor_permission,
            using=using,
            actor_credential=actor_credential,
            actor_capability=actor_capability,
        )
        credential = APICredential.objects.using(using).get(pk=credential_id)
        if credential.revision != expected_revision:
            raise RevisionConflict(expected=expected_revision, actual=credential.revision)
        if credential.revoked_at is not None:
            return credential
        credential.revoked_at = timezone.now()
        credential.revision += 1
        credential.save(
            using=using,
            update_fields=("revoked_at", "revision", "updated_at"),
        )
        _audit_credential(
            actor_principal=actor,
            credential=credential,
            action="management.credential.revoked",
            operation="management.credential.revoke",
            idempotency_key=idempotency_key,
            changes={"revoked": True},
            using=using,
        )
        return credential


def revoke_credential_once(
    *,
    actor_principal: APIPrincipal,
    credential_id: uuid.UUID,
    expected_revision: int,
    idempotency_key: str,
    actor_permission: str,
    actor_credential: APICredential | None = None,
    actor_capability: Capability | None = None,
    using: str = "default",
) -> OneTimeCommandResult:
    request: JsonObject = {
        "credential_id": str(credential_id),
        "expected_revision": expected_revision,
    }

    def command() -> OneTimeCommandResult:
        credential = revoke_credential(
            actor_principal=actor_principal,
            credential_id=credential_id,
            expected_revision=expected_revision,
            actor_permission=actor_permission,
            idempotency_key=idempotency_key,
            actor_credential=actor_credential,
            actor_capability=actor_capability,
            using=using,
        )
        if credential.revoked_at is None:
            raise CredentialStateConflict("credential was not revoked")
        credential.principal = APIPrincipal.objects.get(pk=credential.principal_id)
        safe = present_credential(credential)
        return OneTimeCommandResult(response=safe, safe_result=safe)

    return execute_one_time_idempotent(
        principal=actor_principal,
        operation="management.credential.revoke",
        key=idempotency_key,
        request=request,
        command=command,
        replay_safe=True,
        using=using,
    )


def note_credential_used(
    credential: APICredential,
    *,
    now=None,
    using: str = "default",
) -> bool:
    observed_at = now or timezone.now()
    cutoff = observed_at - LAST_USED_WRITE_INTERVAL
    prior_wrote = db_router._wrote_in_request.get()
    prior_lsn = db_router._committed_lsn.get()
    try:
        updated = (
            APICredential.objects.using(using)
            .filter(
                pk=credential.pk,
                revoked_at__isnull=True,
            )
            .filter(Q(last_used_at__isnull=True) | Q(last_used_at__lte=cutoff))
            .update(last_used_at=observed_at)
        )
    finally:
        # Usage telemetry doesn't affect read-your-own-writes. Preserve any
        # existing pin and the WAL position already sampled for business writes.
        db_router._wrote_in_request.set(prior_wrote)
        db_router._committed_lsn.set(prior_lsn)
    return updated == 1


def issue_manageable_credential_once(
    *,
    actor_principal: APIPrincipal,
    target_principal_id: uuid.UUID,
    using: str = "default",
    **kwargs,
) -> OneTimeCommandResult:
    target = (
        manageable_service_principals(actor_principal, using=using)
        .filter(pk=target_principal_id)
        .first()
    )
    if target is None:
        raise CredentialStateConflict("target principal is unavailable")
    return issue_credential_once(
        actor_principal=actor_principal,
        target_principal_id=target.id,
        using=using,
        **kwargs,
    )


def rotate_manageable_credential_once(
    *, actor_principal: APIPrincipal, credential_id: uuid.UUID, using: str = "default", **kwargs
) -> OneTimeCommandResult:
    credential = (
        manageable_credentials(actor_principal, using=using).filter(pk=credential_id).first()
    )
    if credential is None:
        raise CredentialStateConflict("credential is unavailable")
    return rotate_credential_once(
        actor_principal=actor_principal,
        credential_id=credential.id,
        using=using,
        **kwargs,
    )


def revoke_manageable_credential_once(
    *, actor_principal: APIPrincipal, credential_id: uuid.UUID, using: str = "default", **kwargs
) -> OneTimeCommandResult:
    credential = (
        manageable_credentials(actor_principal, using=using).filter(pk=credential_id).first()
    )
    if credential is None:
        raise CredentialStateConflict("credential is unavailable")
    return revoke_credential_once(
        actor_principal=actor_principal,
        credential_id=credential.id,
        using=using,
        **kwargs,
    )
