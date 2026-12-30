from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum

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

logger = logging.getLogger(__name__)

_TOKEN_INPUT_KEYS = frozenset({"access_token", "authorization", "bearer", "token"})
_INLINE_SAFE_POLICIES = frozenset({staff_or_active_principal, _management_function_policy})
_LEAN_RATE_CLIENTS: set[int] = set()


def _ensure_lean_management_rate_pool() -> None:
    """Disable per-request Redis PING and CLIENT SETINFO on ``management_rate``.

    ``core.cache_backends`` sets ``health_check_interval=0`` and omits
    ``CLIENT SETINFO`` on ``FailOpenRedisCache`` (``default`` /
    ``anonymous_pages``) because production's 2x4x2 worker threads idle >30s
    between management polls, causing a PING before almost every ``EVAL``
    (``c=2.9`` on ``/api/v1/admin/events`` and ``/livestream``).  The plain
    ``RedisCache`` used for ``management_rate`` kept the 30s health check and
    default lib metadata; tuning its pool options here (with a 1-attempt
    reconnect retry on dropped connections) keeps fail-closed outage detection
    while cutting warm management API Redis round trips to 1 ``EVAL``.
    """

    try:
        from django.core.cache import caches

        from core.cache_backends import MANAGEMENT_RATE_CACHE_ALIAS

        backend = caches[MANAGEMENT_RATE_CACHE_ALIAS]
    except Exception:
        return
    cache_client = getattr(backend, "_cache", None)
    if cache_client is None:
        return
    client_id = id(cache_client)
    if client_id in _LEAN_RATE_CLIENTS:
        return
    pool_options = getattr(cache_client, "_pool_options", None)
    if not isinstance(pool_options, dict):
        return
    try:
        from redis.backoff import NoBackoff
        from redis.exceptions import ConnectionError as RedisConnectionError
        from redis.retry import Retry
    except Exception:
        return

    lean_updates: dict[str, object] = {
        "health_check_interval": 0,
        "lib_name": None,
        "lib_version": None,
    }
    if "retry" not in pool_options:
        lean_updates["retry"] = Retry(NoBackoff(), 1, supported_errors=(RedisConnectionError,))
    if "retry_on_error" not in pool_options:
        lean_updates["retry_on_error"] = [RedisConnectionError]
    pool_options.update(lean_updates)

    pools = getattr(cache_client, "_pools", None)
    if isinstance(pools, dict):
        for pool in pools.values():
            conn_kwargs = getattr(pool, "connection_kwargs", None)
            if isinstance(conn_kwargs, dict):
                conn_kwargs["health_check_interval"] = 0
                conn_kwargs["lib_name"] = None
                conn_kwargs["lib_version"] = None
                conn_kwargs.setdefault(
                    "retry", lean_updates.get("retry", pool_options.get("retry"))
                )
                conn_kwargs.setdefault(
                    "retry_on_error",
                    lean_updates.get("retry_on_error", pool_options.get("retry_on_error")),
                )
            for bucket_attr in ("_available_connections", "_in_use_connections"):
                conns = getattr(pool, bucket_attr, None)
                if conns:
                    for conn in list(conns):
                        if hasattr(conn, "health_check_interval"):
                            conn.health_check_interval = 0
                        if hasattr(conn, "next_health_check"):
                            conn.next_health_check = 0
    _LEAN_RATE_CLIENTS.add(client_id)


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

    # Read the credential, principal, linked user/identity, and required
    # permission grant in one primary SELECT so every revocation, rotation,
    # expiry, user deactivation, identity quarantine, or permission removal
    # (including bulk .update() calls, management commands, Django admin, and
    # Redis outages) refuses the very next call.
    credential = _load_credential(
        parsed.prefix,
        using="default",
        required_permission=required_permission,
    )
    _ensure_lean_management_rate_pool()
    if credential is None:
        try:
            _, allowed = rate_counters.reserve(
                adaptive_name,
                1,
                limit=ADAPTIVE_RATE_LIMIT,
                window_seconds=seconds,
            )
        except rate_counters.CounterUnavailable:
            _reject_unknown_prefix(adaptive_prefix, parsed.secret)
        else:
            if not allowed:
                _raise_rate(RateLimitExceeded(rate_counters.window(seconds)[1]))
            dummy_verify(parsed.secret)
            raise authentication_required()

    assert credential is not None
    # Flagged credentials skip rate admission after authentication and authorization.
    inline_admit = not credential.rate_limit_exempt and _can_inline_admit(
        credential,
        now=timezone.now(),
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
    verified = None
    try:
        check = rate_counters.check_auth_and_admit(
            credential_id=credential.pk,
            secret_digest=credential.secret_digest,
            secret=parsed.secret,
            adaptive_name=adaptive_name,
            adaptive_limit=ADAPTIVE_RATE_LIMIT,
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
                post_verify_eligible = _is_credential_eligible(
                    credential,
                    now=timezone.now(),
                )
                cold_inline_admit = inline_admit and post_verify_eligible
                admitted, _ = rate_counters.finish_verified_and_admit(
                    credential_id=credential.pk,
                    secret_digest=credential.secret_digest,
                    secret=parsed.secret,
                    adaptive_name=adaptive_name,
                    adaptive_bucket=check.bucket,
                    admit_name=admit_name if cold_inline_admit else None,
                    admit_cost=admit_cost if cold_inline_admit else 0,
                    admit_limit=admit_limit if cold_inline_admit else 0,
                    window_seconds=seconds,
                )
                if not post_verify_eligible:
                    raise authentication_required()
                if cold_inline_admit:
                    outcome = (
                        CapabilityAdmission.ADMITTED
                        if admitted
                        else AdmitRateLimited(retry_after=rate_counters.window(seconds)[1])
                    )
    except rate_counters.CounterUnavailable:
        # A failed finish does not undo a successful digest check that ran
        # under an adaptive reservation. Only admission still needs fallback.
        if verified is None:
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
    if not _is_credential_eligible(credential, now=timezone.now()):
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
    if identity.credential.rate_limit_exempt:
        logger.info(
            "management_rate_exempt_admitted",
            extra={
                "api_principal_id": str(identity.principal.id),
                "cost_class": cost_class,
                "cost": cost,
            },
        )
        return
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
