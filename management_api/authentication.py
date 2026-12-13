from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from django.db import router
from django.http import HttpRequest
from django.utils import timezone

from accounts.identity_resolution import identity_state_eligible
from core.capabilities import Capability, staff_or_active_principal
from management_auth import rate_counters
from management_auth.constants import ADAPTIVE_RATE_LIMIT, LAST_USED_WRITE_INTERVAL
from management_auth.models import APICredential, APIPrincipal
from management_auth.rate_counters import AuthCheckStatus
from management_auth.rate_limits import (
    RateLimitExceeded,
    RateLimitUnavailable,
    adaptive_counter_name,
    admit_management,
    limit_for_cost_class,
    principal_counter_name,
    rate_window_seconds,
    verify_with_adaptive_limit,
)
from management_auth.runtime_capabilities import _management_function_policy
from management_auth.services import (
    credential_permission_expression,
    note_credential_used,
    principal_has_permission,
)
from management_auth.tokens import PREFIX_PATTERN, dummy_verify, parse_token, verify_secret

from .errors import APIError, authentication_required, permission_denied

_TOKEN_INPUT_KEYS = frozenset({"access_token", "authorization", "bearer", "token"})
_INLINE_SAFE_POLICIES = frozenset({staff_or_active_principal, _management_function_policy})


@dataclass(frozen=True, slots=True)
class APIIdentity:
    principal: APIPrincipal
    credential: APICredential


class CapabilityAdmission(Enum):
    ADMITTED = "admitted"
    DEFERRED = "deferred"


@dataclass(frozen=True, slots=True)
class AdmitRateLimited:
    retry_after: int


AdmissionOutcome = CapabilityAdmission | AdmitRateLimited


def _raise_rate(error: RateLimitExceeded | RateLimitUnavailable) -> None:
    retry_after = error.retry_after if isinstance(error, RateLimitExceeded) else 60
    raise APIError(
        429,
        "rate_limited",
        "The management API rate limit was reached.",
        headers={"Retry-After": str(retry_after)},
    ) from error


def _reject_alternate_sources(request: HttpRequest) -> None:
    if any(key.casefold() in _TOKEN_INPUT_KEYS for key in request.GET):
        raise authentication_required()
    if any(key.casefold() in _TOKEN_INPUT_KEYS for key in request.COOKIES):
        raise authentication_required()
    if request.content_type in {
        "application/x-www-form-urlencoded",
        "multipart/form-data",
    }:
        raise authentication_required()


def _dummy_rejected(secret: str) -> bool:
    dummy_verify(secret)
    return False


def _load_credential(
    prefix: str,
    *,
    using: str,
    required_permission: str | None = None,
) -> APICredential | None:
    queryset = APICredential.objects.using(using).select_related(
        "principal",
        "principal__user",
        "principal__user__identity",
    )
    if required_permission is not None:
        expr = credential_permission_expression(required_permission, using=using)
        if expr is not None:
            queryset = queryset.annotate(_has_required_permission=expr)
    credential = queryset.filter(prefix=prefix).order_by().first()
    if credential is not None and required_permission is not None:
        credential._checked_permission = required_permission  # type: ignore[attr-defined]
    return credential


def _is_credential_eligible(credential: APICredential, *, now) -> bool:
    principal = credential.principal
    rotated_out = credential.rotated_at is not None and (
        credential.overlap_expires_at is None or credential.overlap_expires_at <= now
    )
    linked_user_disabled = principal.kind == APIPrincipal.Kind.HUMAN and (
        principal.user is None
        or not principal.user.is_active
        # Quarantine revokes the human management credential path too; the
        # denial is the same generic authentication_required (audit BE-08).
        or not identity_state_eligible(principal.user)
    )
    return not (
        credential.digest_algorithm != "pbkdf2_sha256"
        or credential.digest_version != 1
        or credential.expires_at <= now
        or credential.revoked_at is not None
        or rotated_out
        or not principal.is_active
        or linked_user_disabled
    )


def _has_preloaded_or_live_permission(
    credential: APICredential,
    principal: APIPrincipal,
    permission: str,
) -> bool:
    if getattr(credential, "_checked_permission", None) == permission and hasattr(
        credential, "_has_required_permission"
    ):
        if principal.kind == APIPrincipal.Kind.SERVICE:
            return principal.user_id is None and bool(
                credential._has_required_permission  # type: ignore[attr-defined]
            )
        user = principal.user
        return bool(
            user is not None
            and user.is_active
            and identity_state_eligible(user)
            and credential._has_required_permission  # type: ignore[attr-defined]
        )
    return principal_has_permission(principal, permission)


def _can_inline_admit(
    credential: APICredential,
    *,
    now,
    capability: Capability | None,
    method_allowed: bool,
    admit_cost_class: str | None,
    admit_cost: int,
) -> bool:
    if (
        capability is None
        or not method_allowed
        or admit_cost_class is None
        or admit_cost <= 0
        or not _is_credential_eligible(credential, now=now)
    ):
        return False
    policy = capability.function_policy
    if policy is not None and policy not in _INLINE_SAFE_POLICIES:
        return False
    principal = credential.principal
    if capability.key not in credential.scopes:
        return False
    if not _has_preloaded_or_live_permission(credential, principal, capability.django_permission):
        return False
    return policy is None or policy(principal, credential) is True


def _parse_bearer(
    request: HttpRequest,
    *,
    reject_alternate_sources: bool,
):
    if reject_alternate_sources:
        _reject_alternate_sources(request)
    header = request.META.get("HTTP_AUTHORIZATION", "")
    if not isinstance(header, str) or "," in header or not header.startswith("Bearer "):
        raise authentication_required()
    raw = header.removeprefix("Bearer ")
    if not raw or raw != raw.strip() or " " in raw:
        raise authentication_required()
    parsed = parse_token(raw)
    if parsed is None:
        raise authentication_required()
    return parsed


def _reject_unknown_prefix(adaptive_prefix: str, secret: str) -> None:
    try:
        verify_with_adaptive_limit(
            prefix=adaptive_prefix,
            verifier=lambda: _dummy_rejected(secret),
        )
    except (RateLimitExceeded, RateLimitUnavailable) as error:
        _raise_rate(error)
    raise authentication_required()


def _authenticate_core(
    request: HttpRequest,
    *,
    reject_alternate_sources: bool = True,
    capability: Capability | None = None,
    method_allowed: bool = True,
    admit_cost_class: str | None = None,
    admit_cost: int = 0,
) -> tuple[APIIdentity, AdmissionOutcome]:
    parsed = _parse_bearer(request, reject_alternate_sources=reject_alternate_sources)
    required_permission = capability.django_permission if capability is not None else None
    adaptive_prefix = parsed.prefix if PREFIX_PATTERN.fullmatch(parsed.prefix) else "invalid"
    adaptive_name = adaptive_counter_name(adaptive_prefix)
    seconds = rate_window_seconds()

    # Safe GET/HEAD requests read from the local streaming standby via the read
    # router, while lifecycle mutations set short-lived Redis fences so a
    # rotated, revoked, disabled, or newly minted credential falls back to
    # ``default`` immediately even before WAL replay catches up.
    used_db = router.db_for_read(APICredential)
    credential = _load_credential(
        parsed.prefix,
        using=used_db,
        required_permission=required_permission,
    )
    if credential is None:
        try:
            created_on_primary, _, allowed = rate_counters.check_unknown_prefix(
                prefix=parsed.prefix,
                adaptive_name=adaptive_name,
                check_created=(used_db != "default"),
                adaptive_limit=ADAPTIVE_RATE_LIMIT,
                window_seconds=seconds,
            )
        except rate_counters.CounterUnavailable:
            if used_db != "default":
                used_db = "default"
                credential = _load_credential(
                    parsed.prefix,
                    using="default",
                    required_permission=required_permission,
                )
            if credential is None:
                _reject_unknown_prefix(adaptive_prefix, parsed.secret)
        else:
            if created_on_primary and used_db != "default":
                used_db = "default"
                credential = _load_credential(
                    parsed.prefix,
                    using="default",
                    required_permission=required_permission,
                )
                if credential is None:
                    _reject_unknown_prefix(adaptive_prefix, parsed.secret)
            else:
                if not allowed:
                    _raise_rate(RateLimitExceeded(rate_counters.window(seconds)[1]))
                dummy_verify(parsed.secret)
                raise authentication_required()

    assert credential is not None
    now = timezone.now()
    inline_admit = _can_inline_admit(
        credential,
        now=now,
        capability=capability,
        method_allowed=method_allowed,
        admit_cost_class=admit_cost_class,
        admit_cost=admit_cost,
    )
    admit_name = (
        principal_counter_name(admit_cost_class, credential.principal_id)
        if inline_admit and admit_cost_class is not None
        else None
    )
    admit_limit = (
        limit_for_cost_class(admit_cost_class)
        if inline_admit and admit_cost_class is not None
        else 0
    )

    outcome: AdmissionOutcome = CapabilityAdmission.DEFERRED
    try:
        check = rate_counters.check_auth_and_admit(
            prefix=parsed.prefix,
            principal_id=credential.principal_id,
            credential_id=credential.pk,
            secret_digest=credential.secret_digest,
            secret=parsed.secret,
            adaptive_name=adaptive_name,
            adaptive_limit=ADAPTIVE_RATE_LIMIT,
            check_fence=(used_db != "default"),
            admit_name=admit_name,
            admit_cost=admit_cost if inline_admit else 0,
            admit_limit=admit_limit,
            window_seconds=seconds,
        )
        if check.status is AuthCheckStatus.FENCED and used_db != "default":
            used_db = "default"
            reloaded = _load_credential(
                parsed.prefix,
                using="default",
                required_permission=required_permission,
            )
            if reloaded is None:
                _reject_unknown_prefix(adaptive_prefix, parsed.secret)
            assert reloaded is not None
            credential = reloaded
            now = timezone.now()
            inline_admit = _can_inline_admit(
                credential,
                now=now,
                capability=capability,
                method_allowed=method_allowed,
                admit_cost_class=admit_cost_class,
                admit_cost=admit_cost,
            )
            admit_name = (
                principal_counter_name(admit_cost_class, credential.principal_id)
                if inline_admit and admit_cost_class is not None
                else None
            )
            admit_limit = (
                limit_for_cost_class(admit_cost_class)
                if inline_admit and admit_cost_class is not None
                else 0
            )
            check = rate_counters.check_auth_and_admit(
                prefix=parsed.prefix,
                principal_id=credential.principal_id,
                credential_id=credential.pk,
                secret_digest=credential.secret_digest,
                secret=parsed.secret,
                adaptive_name=adaptive_name,
                adaptive_limit=ADAPTIVE_RATE_LIMIT,
                check_fence=False,
                admit_name=admit_name,
                admit_cost=admit_cost if inline_admit else 0,
                admit_limit=admit_limit,
                window_seconds=seconds,
            )

        if check.status is AuthCheckStatus.ADAPTIVE_LIMITED:
            _raise_rate(RateLimitExceeded(rate_counters.window(seconds)[1]))
        elif check.status is AuthCheckStatus.VERIFIED:
            verified = True
            if check.admitted:
                outcome = CapabilityAdmission.ADMITTED
        elif check.status is AuthCheckStatus.VERIFIED_ADMIT_LIMITED:
            verified = True
            outcome = AdmitRateLimited(retry_after=rate_counters.window(seconds)[1])
        else:
            assert check.status is AuthCheckStatus.NEED_VERIFY
            verified = verify_secret(parsed.secret, credential.secret_digest)
            if verified:
                admitted, _ = rate_counters.finish_verified_and_admit(
                    credential_id=credential.pk,
                    secret_digest=credential.secret_digest,
                    secret=parsed.secret,
                    adaptive_name=adaptive_name,
                    admit_name=admit_name,
                    admit_cost=admit_cost if inline_admit else 0,
                    admit_limit=admit_limit,
                    window_seconds=seconds,
                )
                if inline_admit:
                    outcome = (
                        CapabilityAdmission.ADMITTED
                        if admitted
                        else AdmitRateLimited(retry_after=rate_counters.window(seconds)[1])
                    )
    except rate_counters.CounterUnavailable:
        if used_db != "default":
            used_db = "default"
            reloaded = _load_credential(
                parsed.prefix,
                using="default",
                required_permission=required_permission,
            )
            if reloaded is None:
                _reject_unknown_prefix(adaptive_prefix, parsed.secret)
            assert reloaded is not None
            credential = reloaded
            now = timezone.now()
        try:
            verified = verify_with_adaptive_limit(
                prefix=parsed.prefix,
                verifier=lambda: verify_secret(parsed.secret, credential.secret_digest),
            )
        except (RateLimitExceeded, RateLimitUnavailable) as error:
            _raise_rate(error)
        outcome = CapabilityAdmission.DEFERRED

    if not verified:
        raise authentication_required()
    if not _is_credential_eligible(credential, now=now):
        raise authentication_required()
    return APIIdentity(principal=credential.principal, credential=credential), outcome


def authenticate(
    request: HttpRequest,
    *,
    reject_alternate_sources: bool = True,
) -> APIIdentity:
    # The compatibility API reuses this authentication for its Bearer scheme
    # but keeps its historical form-encoded POST bodies, which carry no token
    # material (the header is the only accepted source), so it opts out of the
    # form content-type part of the alternate-source guard.
    identity, _ = _authenticate_core(
        request,
        reject_alternate_sources=reject_alternate_sources,
    )
    return identity


def authenticate_for_capability(
    request: HttpRequest,
    capability: Capability,
    *,
    method_allowed: bool,
    admit_cost_class: str | None,
    admit_cost: int,
) -> tuple[APIIdentity, AdmissionOutcome]:
    """Authenticate, preload permission grant, and batch rate admission in one Redis ``EVAL``."""

    return _authenticate_core(
        request,
        reject_alternate_sources=True,
        capability=capability,
        method_allowed=method_allowed,
        admit_cost_class=admit_cost_class,
        admit_cost=admit_cost,
    )


def complete_capability_admission(
    identity: APIIdentity,
    outcome: AdmissionOutcome,
    *,
    cost_class: str,
    cost: int,
) -> None:
    if outcome is CapabilityAdmission.ADMITTED:
        return
    if isinstance(outcome, AdmitRateLimited):
        _raise_rate(RateLimitExceeded(outcome.retry_after))
    try:
        admit_management(
            cost_class=cost_class,
            cost=cost,
            principal=identity.principal,
        )
    except (RateLimitExceeded, RateLimitUnavailable) as error:
        _raise_rate(error)


def authorize(identity: APIIdentity, capability) -> None:
    principal = identity.principal
    if capability.key not in identity.credential.scopes:
        raise permission_denied()
    if not _has_preloaded_or_live_permission(
        identity.credential,
        principal,
        capability.django_permission,
    ):
        raise permission_denied()
    if capability.function_policy is not None:
        try:
            if capability.function_policy(principal, identity.credential) is not True:
                raise permission_denied()
        except APIError:
            raise
        except Exception as error:
            raise permission_denied() from error


def mark_used(identity: APIIdentity) -> None:
    # ``last_used_at`` is only rewritten every LAST_USED_WRITE_INTERVAL; the
    # row read at authentication already says whether it is due, so a recent
    # stamp costs no UPDATE statement and no Redis call.
    now = timezone.now()
    last_used_at = identity.credential.last_used_at
    if last_used_at is not None and last_used_at > now - LAST_USED_WRITE_INTERVAL:
        return
    stamp = int(last_used_at.timestamp()) if last_used_at is not None else 0
    if not rate_counters.claim_last_used_write(
        credential_id=identity.credential.pk,
        last_used_timestamp=stamp,
    ):
        return
    if note_credential_used(identity.credential, now=now):
        identity.credential.last_used_at = now
