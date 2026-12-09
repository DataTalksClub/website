from __future__ import annotations

from dataclasses import dataclass

from django.http import HttpRequest
from django.utils import timezone

from accounts.identity_resolution import identity_state_eligible
from management_auth.constants import LAST_USED_WRITE_INTERVAL
from management_auth.models import APICredential, APIPrincipal
from management_auth.rate_counters import recently_verified, remember_verified
from management_auth.rate_limits import (
    RateLimitExceeded,
    RateLimitUnavailable,
    verify_with_adaptive_limit,
)
from management_auth.services import note_credential_used, principal_has_permission
from management_auth.tokens import PREFIX_PATTERN, dummy_verify, parse_token, verify_secret

from .errors import APIError, authentication_required, permission_denied

_TOKEN_INPUT_KEYS = frozenset({"access_token", "authorization", "bearer", "token"})


@dataclass(frozen=True, slots=True)
class APIIdentity:
    principal: APIPrincipal
    credential: APICredential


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


def authenticate(
    request: HttpRequest,
    *,
    reject_alternate_sources: bool = True,
) -> APIIdentity:
    # The compatibility API reuses this authentication for its Bearer scheme
    # but keeps its historical form-encoded POST bodies, which carry no token
    # material (the header is the only accepted source), so it opts out of the
    # form content-type part of the alternate-source guard.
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

    # The credential row is read on the primary on every call, even when the
    # secret check below is served from the verified cache, so a revocation,
    # rotation or expiry refuses the very next call.  The identity row rides
    # along so the eligibility check needs no statement of its own.
    credential = (
        APICredential.objects.using("default")
        .select_related("principal", "principal__user", "principal__user__identity")
        .filter(prefix=parsed.prefix)
        .first()
    )
    if credential is None:
        try:
            verify_with_adaptive_limit(
                prefix=(parsed.prefix if PREFIX_PATTERN.fullmatch(parsed.prefix) else "invalid"),
                verifier=lambda: _dummy_rejected(parsed.secret),
            )
        except (RateLimitExceeded, RateLimitUnavailable) as error:
            _raise_rate(error)
        raise authentication_required()

    if recently_verified(
        credential_id=credential.pk,
        secret_digest=credential.secret_digest,
        secret=parsed.secret,
    ):
        # Intake cc786590: this exact secret matched this exact stored digest
        # within the last couple of minutes; skip the 1.2M-iteration PBKDF2
        # and the failed-secret limiter (a cached success is never a failure).
        verified = True
    else:
        try:
            verified = verify_with_adaptive_limit(
                prefix=parsed.prefix,
                verifier=lambda: verify_secret(parsed.secret, credential.secret_digest),
            )
        except (RateLimitExceeded, RateLimitUnavailable) as error:
            _raise_rate(error)
        if verified:
            remember_verified(
                credential_id=credential.pk,
                secret_digest=credential.secret_digest,
                secret=parsed.secret,
            )
    if not verified:
        raise authentication_required()

    now = timezone.now()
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
    if (
        credential.digest_algorithm != "pbkdf2_sha256"
        or credential.digest_version != 1
        or credential.expires_at <= now
        or credential.revoked_at is not None
        or rotated_out
        or not principal.is_active
        or linked_user_disabled
    ):
        raise authentication_required()
    return APIIdentity(principal=principal, credential=credential)


def authorize(identity: APIIdentity, capability) -> None:
    principal = identity.principal
    if capability.key not in identity.credential.scopes:
        raise permission_denied()
    if not principal_has_permission(principal, capability.django_permission):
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
    # stamp costs no UPDATE statement (and does not pin the request's reads
    # to the primary).
    last_used_at = identity.credential.last_used_at
    if last_used_at is not None and last_used_at > timezone.now() - LAST_USED_WRITE_INTERVAL:
        return
    note_credential_used(identity.credential)
