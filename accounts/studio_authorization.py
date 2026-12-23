"""Deny-by-default Studio authorization independent of Django superuser shortcuts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from core.capabilities import Capability
from core.request_cache import memoized

from .identity_resolution import identity_state_eligible
from .studio_sessions import (
    DatabaseStaffSessionAdapter,
    StaffSessionAdapter,
    StaffSessionEvidence,
    refresh_user,
)


class StudioAuthenticationRequired(PermissionError):
    pass


class StudioAuthorizationDenied(PermissionError):
    pass


_TARGET_NOT_SUPPLIED = object()


@dataclass(frozen=True, slots=True)
class StudioPrincipal:
    user: Any
    session: StaffSessionEvidence
    capability: Capability


def _request_cached_user(user_id: Any) -> Any | None:
    """Return the current database row for ``user_id``, once per request.

    Every Studio page authorizes once per navigation capability (intake
    t4439u: ~20 ``authorize_studio_request`` calls per render, each
    re-reading the user row).  The row cannot change under a single
    request except through this request itself, so one read per request
    is the same evidence with ~19 fewer primary statements.
    """

    return memoized(
        ("accounts.studio_authorization", "user", user_id),
        lambda: refresh_user(user_id),
    )


def _request_permission_set(user_id: Any) -> frozenset[str]:
    """All explicit ``app_label.codename`` grants for ``user_id``, once per request.

    One small read backs every ``has_explicit_permission`` call, turning the
    per-capability fan-out into in-memory membership tests with identical
    deny-by-default semantics.  A single ``OR`` query (not two) keeps the
    pinned studio budgets: the previous short-circuit did one ``EXISTS``
    on a direct hit, so the bulk load must cost one statement too.
    """

    def _load() -> frozenset[str]:
        from django.contrib.auth.models import Permission
        from django.db.models import Q

        # Order is irrelevant (callers test membership in a frozenset), so
        # clear the model's default ordering: the DISTINCT + ORDER BY was
        # pure sort cost on every Studio request.
        rows = (
            Permission.objects.filter(Q(user__pk=user_id) | Q(group__user__pk=user_id))
            .order_by()
            .distinct()
            .values_list("content_type__app_label", "codename")
        )
        return frozenset(f"{app_label}.{codename}" for app_label, codename in rows)

    return memoized(("accounts.studio_authorization", "permissions", user_id), _load)


def _request_identity_eligible(user: Any) -> bool:
    """Whether ``user``'s identity state may hold access, once per request."""

    user_id = getattr(user, "pk", None)
    return memoized(
        ("accounts.studio_authorization", "identity_eligible", user_id),
        lambda: identity_state_eligible(user),
    )


def has_explicit_permission(user: Any, permission: str) -> bool:
    """Check explicit assignments only; is_staff/superuser never bypass the registry."""

    try:
        app_label, codename = permission.split(".", 1)
    except ValueError:
        return False
    user_id = getattr(user, "pk", None)
    if user_id is None:
        direct = user.user_permissions.filter(
            content_type__app_label=app_label,
            codename=codename,
        ).exists()
        if direct:
            return True
        return user.groups.filter(
            permissions__content_type__app_label=app_label,
            permissions__codename=codename,
        ).exists()
    return f"{app_label}.{codename}" in _request_permission_set(user_id)


def authorize_studio_request(
    *,
    request_user: Any,
    session_reference: object,
    capability: Capability,
    adapter: StaffSessionAdapter | None = None,
    target: Any = _TARGET_NOT_SUPPLIED,
    fields: tuple[str, ...] = (),
) -> StudioPrincipal:
    if not bool(getattr(request_user, "is_authenticated", False)):
        raise StudioAuthenticationRequired
    user = _request_cached_user(getattr(request_user, "pk", None))
    if (
        user is None
        or not user.is_active
        or not user.is_staff
        # A quarantined staff account loses Studio authority too; the denial
        # is the same generic StudioAuthorizationDenied (audit BE-08).
        or not _request_identity_eligible(user)
    ):
        raise StudioAuthorizationDenied
    if not has_explicit_permission(user, capability.django_permission):
        from .course_operator_scope import (
            SCOPED_COURSE_CAPABILITY_KEYS,
            has_any_course_operator_scope,
        )

        has_scope = getattr(user, "_has_course_operator_scope", None)
        if has_scope is None:
            has_scope = has_any_course_operator_scope(user)
        if not (capability.key in SCOPED_COURSE_CAPABILITY_KEYS and has_scope):
            raise StudioAuthorizationDenied
    try:
        evidence = (adapter or DatabaseStaffSessionAdapter()).resolve(
            reference=session_reference,
            user_id=user.pk,
        )
    except Exception as error:
        raise StudioAuthorizationDenied from error
    if evidence is None:
        raise StudioAuthorizationDenied
    if capability.function_policy is not None:
        try:
            if capability.function_policy(user, evidence) is not True:
                raise StudioAuthorizationDenied
        except StudioAuthorizationDenied:
            raise
        except Exception as error:
            raise StudioAuthorizationDenied from error
    if target is not _TARGET_NOT_SUPPLIED:
        if capability.object_policy is None:
            raise StudioAuthorizationDenied
        try:
            if capability.object_policy(user, target) is not True:
                raise StudioAuthorizationDenied
        except StudioAuthorizationDenied:
            raise
        except Exception as error:
            raise StudioAuthorizationDenied from error
    if fields:
        if capability.field_policy is None:
            raise StudioAuthorizationDenied
        for field in fields:
            try:
                if capability.field_policy(user, field) is not True:
                    raise StudioAuthorizationDenied
            except StudioAuthorizationDenied:
                raise
            except Exception as error:
                raise StudioAuthorizationDenied from error
    return StudioPrincipal(user=user, session=evidence, capability=capability)
