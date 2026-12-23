"""Studio presentation adapter authorization."""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from typing import Any

from django.http import (
    HttpRequest,
    HttpResponse,
    HttpResponseForbidden,
    HttpResponseNotAllowed,
    HttpResponseRedirect,
)
from django.shortcuts import render, resolve_url
from django.utils.http import urlencode

from accounts.studio_authorization import (
    StudioAuthenticationRequired,
    StudioAuthorizationDenied,
    authorize_studio_request,
)
from accounts.studio_recovery import staff_session_renewal
from accounts.studio_sessions import session_reference
from core.audit import AuditWriteContext, record_audit_event
from core.idempotency import hash_idempotency_key
from core.models import AuditEvent
from management_registry import CAPABILITY_REGISTRY

_AUDITED_COMMAND_CAPABILITIES = frozenset(
    {
        "site.settings.write",
        "slack.applications.review",
        "slack.applications.linkedin_review",
        "slack.branches.suspend",
        "slack.members.slack_status",
        "slack.destination.rotate",
        "slack.reconciliation.apply",
        "slack.invite_recovery.apply",
        "slack.member_joins.outcome",
        "slack.appeals.decide",
        "site.navigation.write",
        "studio.audit.export",
    }
)


#: Sentinel for "no cached verdict" in the per-request memo.
_MISSING = object()


def has_studio_capability(request: HttpRequest, key: str) -> bool:
    """Whether the request's Studio session holds the capability named ``key``."""

    # The sidebar checks every navigable capability on every page; without a
    # memo that repeats the full user + permission + session round trip per
    # entry. Verdicts are memoized per request (user, session, capability);
    # the memo is skipped once the request wrote, so a POST that changes
    # grants re-checks live. The page's own authorization also settles its
    # key without another round trip.
    from core.db_router import request_has_written
    from core.request_cache import current_memo

    memo = current_memo()
    user_pk = getattr(getattr(request, "user", None), "pk", None)
    if memo is not None and not request_has_written() and user_pk is not None:
        principal = getattr(request, "studio_principal", None)
        principal_key = getattr(getattr(principal, "capability", None), "key", None)
        if principal_key is not None and principal_key == key:
            return True
        try:
            reference = session_reference(request)
        except Exception:
            reference = None
        memo_key = ("studio.auth.has_capability", user_pk, str(reference), key)
        cached = memo.get(memo_key, _MISSING)
        if cached is not _MISSING:
            return bool(cached)
        verdict = _check_studio_capability(request, key)
        memo[memo_key] = verdict
        return verdict
    return _check_studio_capability(request, key)


def _check_studio_capability(request: HttpRequest, key: str) -> bool:
    """Run one live Studio authorization without consulting the request memo."""

    try:
        authorize_studio_request(
            request_user=request.user,
            session_reference=session_reference(request),
            capability=CAPABILITY_REGISTRY.require(key),
        )
    except (StudioAuthenticationRequired, StudioAuthorizationDenied):
        return False
    return True


def package_studio_authorizer(request: HttpRequest) -> bool:
    """STUDIO_AUTHORIZER for package views: requires explicit global Studio access."""

    from accounts.studio_authorization import has_explicit_permission
    from accounts.studio_roles import STUDIO_ACCESS

    return has_explicit_permission(request.user, STUDIO_ACCESS) and has_studio_capability(
        request, "studio.home.read"
    )


def _safe_login_redirect(request: HttpRequest) -> HttpResponseRedirect:
    login_url = resolve_url("login")
    return HttpResponseRedirect(f"{login_url}?{urlencode({'next': request.path})}")


def _current_studio_denial_actor(request: HttpRequest) -> Any | None:
    """Resolve a current staff identity without trusting the rejected capability."""

    try:
        principal = authorize_studio_request(
            request_user=request.user,
            session_reference=session_reference(request),
            capability=CAPABILITY_REGISTRY.require("studio.home.read"),
        )
    except (StudioAuthenticationRequired, StudioAuthorizationDenied):
        return None
    return principal.user


def audit_capability_denial(
    request: HttpRequest,
    *,
    capability_key: str,
    reason: str,
    idempotency_key: str = "",
    actor: Any | None = None,
) -> None:
    """Match management API denial evidence for a validated Studio identity."""

    capability = CAPABILITY_REGISTRY.require(capability_key)
    principal = getattr(request, "studio_principal", None)
    user = actor if actor is not None else getattr(principal, "user", None)
    actor_id = getattr(user, "pk", None)
    if not bool(getattr(user, "is_authenticated", False)) or actor_id is None:
        return
    actor_ref = f"user:{actor_id}"
    key_hash = ""
    if idempotency_key:
        try:
            key_hash = hash_idempotency_key(
                f"{capability_key}:{actor_ref}",
                idempotency_key,
            )
        except (TypeError, ValueError):
            pass
    record_audit_event(
        action=capability.audit_action,
        target_type="management.command",
        target_label="management-command",
        outcome=AuditEvent.Outcome.DENIED,
        context=AuditWriteContext(
            actor_id=actor_id,
            actor_ref=actor_ref,
            idempotency_key_hash=key_hash,
        ),
        changes={},
        metadata={"reason": reason, "state": "denied"},
    )


def audit_site_settings_denial(
    request: HttpRequest,
    *,
    reason: str,
    idempotency_key: str = "",
    actor: Any | None = None,
) -> None:
    """Match settings API denial evidence for a validated Studio identity."""

    audit_capability_denial(
        request,
        capability_key="site.settings.write",
        reason=reason,
        idempotency_key=idempotency_key,
        actor=actor,
    )


def audit_site_navigation_denial(
    request: HttpRequest,
    *,
    reason: str,
    idempotency_key: str = "",
    actor: Any | None = None,
) -> None:
    """Match navigation API denial evidence for a validated Studio identity."""

    audit_capability_denial(
        request,
        capability_key="site.navigation.write",
        reason=reason,
        idempotency_key=idempotency_key,
        actor=actor,
    )


def capability_required(
    key: str,
) -> Callable[[Callable[..., HttpResponse]], Callable[..., HttpResponse]]:
    def decorate(view: Callable[..., HttpResponse]) -> Callable[..., HttpResponse]:
        @wraps(view)
        def wrapped(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
            capability = CAPABILITY_REGISTRY.get(key)
            if capability is None:
                return HttpResponseForbidden("Studio access denied")
            try:
                request.studio_principal = authorize_studio_request(  # type: ignore[attr-defined]
                    request_user=request.user,
                    session_reference=session_reference(request),
                    capability=capability,
                )
            except StudioAuthenticationRequired:
                if session_reference(request):
                    return HttpResponseForbidden("Studio access denied")
                return _safe_login_redirect(request)
            except StudioAuthorizationDenied:
                # The denial audit runs exactly as it did before the expired-
                # session recovery existed, so it stays first and untouched
                # here.  For a dead StaffSession the denial-actor resolution
                # fails closed and writes nothing, as always.
                if capability.key in _AUDITED_COMMAND_CAPABILITIES:
                    actor = _current_studio_denial_actor(request)
                    if actor is not None:
                        audit_capability_denial(
                            request,
                            capability_key=capability.key,
                            reason="permission_denied",
                            actor=actor,
                        )
                # An otherwise valid staff account whose StaffSession ended is
                # denied like anyone else, but a safe navigational GET may carry
                # the sign-in-again handoff: still a 403, still no
                # authorization, no privileged data, and never for unsafe
                # methods or accounts without the capability's own grant.
                renewal = staff_session_renewal(request, permission=capability.django_permission)
                if renewal is not None:
                    response = render(
                        request,
                        "studio/session_renewal.html",
                        renewal,
                        status=403,
                    )
                    response["Cache-Control"] = "private, no-store"
                    response["X-Robots-Tag"] = "noindex, nofollow"
                    return response
                return HttpResponseForbidden("Studio access denied")
            allowed_methods = {capability.studio.method}
            if capability.studio.method == "GET":
                allowed_methods.add("HEAD")
            if request.method not in allowed_methods:
                if capability.key in _AUDITED_COMMAND_CAPABILITIES:
                    audit_capability_denial(
                        request,
                        capability_key=capability.key,
                        reason="method_not_allowed",
                    )
                return HttpResponseNotAllowed(sorted(allowed_methods))
            return view(request, *args, **kwargs)

        return wrapped

    return decorate


def staff_required(view: Callable[..., HttpResponse]) -> Callable[..., HttpResponse]:
    """Compatibility name for the shell's explicit registered capability."""

    return capability_required("studio.home.read")(view)
