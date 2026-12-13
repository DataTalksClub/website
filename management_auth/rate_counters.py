"""Shared counters, verified-credential markers, and standby fences for the management API.

Intake cc786590 & speed-neon: rate counters and verified-credential markers live
in the ``management_rate`` cache (Redis in production, shared by every worker on
both replicas) in fixed windows, and a successful secret check is remembered so
repeated calls skip the 1.2M-iteration PBKDF2 digest while the credential row is
still read on every call.

On Redis, verification, standby-fence checks, adaptive failure reservation, and
principal rate-budget admission run in single Lua ``EVAL`` round trips instead
of sequential ``GET`` + ``SET NX`` + ``EXISTS`` + ``INCRBY`` / ``DECRBY`` calls;
``LocMemCache`` (tests, local development) runs the equivalent sequential cache
operations.

Fail safe: the alias is a plain ``RedisCache``, so an outage raises here instead
of reading as an empty counter.  The caller then falls back to the primary
database and durable database limiter (``management_auth.rate_limits``): limits
and revocation freshness keep holding while Redis is down.  After an outage the
cache is skipped for ``_OUTAGE_BACKOFF_SECONDS`` so a dead Redis does not add a
socket timeout to every call.

The verified marker and standby fences never store raw secrets, tokens, digests,
or credential prefixes: verified keys are an HMAC-SHA256 under ``SECRET_KEY``
over ``(credential_id, secret_digest, secret)``, fence/claim keys hash their
identifiers with SHA-256, and stored values are integer constants.
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass
from enum import IntEnum
from typing import Any

from django.core.cache import caches
from django.utils.crypto import salted_hmac

from core.cache_backends import MANAGEMENT_RATE_CACHE_ALIAS

logger = logging.getLogger(__name__)

#: How long one successful secret digest check is trusted (seconds).  Aligned
#: with ``LAST_USED_WRITE_INTERVAL`` (15 minutes) so automated 3-15 minute admin
#: polling skips 1.2M-iteration PBKDF2 while re-reading the credential row on
#: every call.
VERIFIED_TTL_SECONDS = 900
#: Standby replication lag fence after a credential/principal mutation (seconds).
FENCE_TTL_SECONDS = 30
#: Concurrent ``last_used_at`` primary write coalescing window (seconds).
LAST_USED_CLAIM_TTL_SECONDS = 60

_VERIFIED_SALT = "dtc:management-auth:verified-secret:v1"
_VERIFIED_PREFIX = "verified"
_COUNTER_PREFIX = "count"
_FENCE_PREFIX = "fence"
_CREATED_PREFIX = "created"
_USED_CLAIM_PREFIX = "used"
_UNUSED_KEY = "unused:0"
_OUTAGE_BACKOFF_SECONDS = 30.0
_unavailable_until = 0.0

_RESERVE_COUNTER_SCRIPT = """
local raw = redis.call('GET', KEYS[1])
local current = tonumber(raw or '0')
local amount = tonumber(ARGV[1])
local limit = tonumber(ARGV[3])
if limit > 0 and (current + amount) > limit then
  return {current + amount, 0}
end
local total = redis.call('INCRBY', KEYS[1], amount)
if not raw then
  redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
end
return {total, 1}
"""

_DECR_COUNTER_SCRIPT = """
if redis.call('EXISTS', KEYS[1]) == 1 then
  return redis.call('DECRBY', KEYS[1], tonumber(ARGV[1]))
end
return 0
"""

_UNKNOWN_PREFIX_SCRIPT = """
if tonumber(ARGV[1]) == 1 and redis.call('EXISTS', KEYS[1]) == 1 then
  return {1, 0, 1}
end
local raw = redis.call('GET', KEYS[2])
local current = tonumber(raw or '0')
local limit = tonumber(ARGV[3])
if (current + 1) > limit then
  return {0, current + 1, 0}
end
local total = redis.call('INCRBY', KEYS[2], 1)
if not raw then
  redis.call('EXPIRE', KEYS[2], tonumber(ARGV[2]))
end
return {0, total, 1}
"""

_AUTH_CHECK_SCRIPT = """
if tonumber(ARGV[1]) == 1 and redis.call('EXISTS', KEYS[1], KEYS[2]) > 0 then
  return {1, 0, 0}
end
if redis.call('GET', KEYS[3]) == '1' then
  if tonumber(ARGV[4]) == 1 then
    local cost = tonumber(ARGV[5])
    local limit = tonumber(ARGV[7])
    local raw = redis.call('GET', KEYS[5])
    local current = tonumber(raw or '0')
    if (current + cost) > limit then
      return {3, current + cost, 0}
    end
    local total = redis.call('INCRBY', KEYS[5], cost)
    if not raw then
      redis.call('EXPIRE', KEYS[5], tonumber(ARGV[6]))
    end
    return {2, total, 1}
  end
  return {2, 0, 0}
end
local adapt_limit = tonumber(ARGV[3])
local adapt_raw = redis.call('GET', KEYS[4])
local adapt_cur = tonumber(adapt_raw or '0')
if (adapt_cur + 1) > adapt_limit then
  return {5, adapt_cur + 1, 0}
end
local failures = redis.call('INCRBY', KEYS[4], 1)
if not adapt_raw then
  redis.call('EXPIRE', KEYS[4], tonumber(ARGV[2]))
end
return {4, failures, 0}
"""

_AUTH_FINISH_SCRIPT = """
if redis.call('EXISTS', KEYS[1]) == 1 then
  local cur = tonumber(redis.call('GET', KEYS[1]) or '0')
  if cur > 0 then
    redis.call('DECRBY', KEYS[1], 1)
  end
end
redis.call('SET', KEYS[2], 1, 'EX', tonumber(ARGV[1]))
if tonumber(ARGV[2]) == 1 then
  local cost = tonumber(ARGV[3])
  local limit = tonumber(ARGV[5])
  local raw = redis.call('GET', KEYS[3])
  local current = tonumber(raw or '0')
  if (current + cost) > limit then
    return {0, current + cost}
  end
  local total = redis.call('INCRBY', KEYS[3], cost)
  if not raw then
    redis.call('EXPIRE', KEYS[3], tonumber(ARGV[4]))
  end
  return {1, total}
end
return {1, 0}
"""


class CounterUnavailable(RuntimeError):
    """The shared counter store could not be used; fall back to the database."""


class AuthCheckStatus(IntEnum):
    FENCED = 1
    VERIFIED = 2
    VERIFIED_ADMIT_LIMITED = 3
    NEED_VERIFY = 4
    ADAPTIVE_LIMITED = 5


@dataclass(frozen=True, slots=True)
class AuthCheckResult:
    status: AuthCheckStatus
    total: int
    admitted: bool


def _backend() -> Any:
    if time.monotonic() < _unavailable_until:
        raise CounterUnavailable("management rate cache in back-off")
    try:
        return caches[MANAGEMENT_RATE_CACHE_ALIAS]
    except Exception as error:  # alias missing (e.g. a test overriding CACHES)
        raise CounterUnavailable("management rate cache is not configured") from error


def _outage(operation: str, error: Exception) -> CounterUnavailable:
    global _unavailable_until
    _unavailable_until = time.monotonic() + _OUTAGE_BACKOFF_SECONDS
    logger.warning(
        "management_rate_cache_unavailable operation=%s exception_type=%s",
        operation,
        type(error).__name__,
    )
    return CounterUnavailable(f"management rate cache {operation} failed")


def reset_outage_backoff() -> None:
    global _unavailable_until
    _unavailable_until = 0.0


def _raw_client_and_keys(backend: Any, keys: list[str]) -> tuple[Any, list[str]] | None:
    """Return ``(redis_client, namespaced_keys)``, or ``None`` on LocMemCache."""

    get_client = getattr(getattr(backend, "_cache", None), "get_client", None)
    if get_client is None:
        return None
    namespaced = [backend.make_and_validate_key(key) for key in keys]
    return get_client(namespaced[0], write=True), namespaced


def _opaque_hash(domain: str, value: object) -> str:
    digest = hashlib.sha256()
    digest.update(b"dtc:management-rate-fence:v1\0")
    digest.update(domain.encode("ascii"))
    digest.update(b"\0")
    digest.update(str(value).encode("utf-8"))
    return digest.hexdigest()


def _fence_prefix_key(prefix: str) -> str:
    return f"{_FENCE_PREFIX}:prefix:{_opaque_hash('prefix', prefix)}"


def _fence_principal_key(principal_id: object) -> str:
    return f"{_FENCE_PREFIX}:principal:{_opaque_hash('principal', principal_id)}"


def _created_prefix_key(prefix: str) -> str:
    return f"{_CREATED_PREFIX}:prefix:{_opaque_hash('created', prefix)}"


def _used_claim_key(credential_id: object, last_used_timestamp: int) -> str:
    return f"{_USED_CLAIM_PREFIX}:{_opaque_hash('used', f'{credential_id}:{last_used_timestamp}')}"


def window(window_seconds: int, now: float | None = None) -> tuple[int, int]:
    """``(bucket, seconds_left)`` of the fixed window holding ``now``."""

    moment = time.time() if now is None else now
    bucket = int(moment // window_seconds)
    left = max(1, int((bucket + 1) * window_seconds - moment) + 1)
    return bucket, left


def _counter_key(name: str, bucket: int) -> str:
    return f"{_COUNTER_PREFIX}:{name}:{bucket}"


def _locmem_reserve(
    backend: Any,
    key: str,
    amount: int,
    *,
    ttl: int,
    limit: int,
) -> tuple[int, bool]:
    if limit > 0:
        existing = backend.get(key)
        current = int(existing) if existing is not None else 0
        if current + amount > limit:
            return current + amount, False
    if backend.add(key, amount, ttl):
        total = amount
    else:
        try:
            total = int(backend.incr(key, amount))
        except ValueError:
            if backend.add(key, amount, ttl):
                total = amount
            else:
                total = int(backend.incr(key, amount))
    if limit > 0 and total > limit:
        try:
            backend.decr(key, amount)
        except ValueError:
            pass
        return total, False
    return total, True


def reserve(
    name: str,
    amount: int,
    *,
    limit: int,
    window_seconds: int,
    now: float | None = None,
) -> tuple[int, bool]:
    """Atomically add ``amount`` if within ``limit`` (1 Redis ``EVAL``)."""

    backend = _backend()
    bucket, _ = window(window_seconds, now)
    key = _counter_key(name, bucket)
    ttl = window_seconds + 5
    try:
        raw = _raw_client_and_keys(backend, [key])
        if raw is not None:
            client, (namespaced,) = raw
            result = client.eval(
                _RESERVE_COUNTER_SCRIPT, 1, namespaced, int(amount), int(ttl), int(limit)
            )
            return int(result[0]), bool(int(result[1]))
        return _locmem_reserve(backend, key, amount, ttl=ttl, limit=limit)
    except CounterUnavailable:
        raise
    except Exception as error:
        raise _outage("reserve", error) from error


def add(name: str, amount: int, *, window_seconds: int, now: float | None = None) -> int:
    """Add ``amount`` to the counter of the current window and return its new total."""

    total, _ = reserve(name, amount, limit=0, window_seconds=window_seconds, now=now)
    return total


def subtract(name: str, amount: int, *, window_seconds: int, now: float | None = None) -> None:
    """Give back ``amount`` taken by :func:`add` in the same window (best effort)."""

    try:
        backend = _backend()
    except CounterUnavailable:
        return
    bucket, _ = window(window_seconds, now)
    key = _counter_key(name, bucket)
    try:
        raw = _raw_client_and_keys(backend, [key])
        if raw is not None:
            client, (namespaced,) = raw
            client.eval(_DECR_COUNTER_SCRIPT, 1, namespaced, int(amount))
            return
        backend.decr(key, amount)
    except ValueError:
        return
    except Exception as error:
        _outage("subtract", error)


def clear_all() -> None:
    """Drop every counter and verified marker (tests and operator resets)."""

    reset_outage_backoff()
    try:
        caches[MANAGEMENT_RATE_CACHE_ALIAS].clear()
    except Exception:
        logger.warning("management rate cache clear failed", exc_info=True)


def _verified_key(*, credential_id: object, secret_digest: str, secret: str) -> str:
    message = f"{credential_id}\0{secret_digest}\0{secret}"
    mac = salted_hmac(_VERIFIED_SALT, message, algorithm="sha256").hexdigest()
    return f"{_VERIFIED_PREFIX}:{mac}"


def recently_verified(*, credential_id: object, secret_digest: str, secret: str) -> bool:
    """Whether this exact secret matched this exact stored digest within the TTL."""

    try:
        backend = _backend()
        key = _verified_key(credential_id=credential_id, secret_digest=secret_digest, secret=secret)
        raw = _raw_client_and_keys(backend, [key])
        if raw is not None:
            client, (namespaced,) = raw
            value = client.get(namespaced)
            return value in (b"1", "1", 1)
        return backend.get(key) == 1
    except CounterUnavailable:
        return False
    except Exception as error:
        _outage("get", error)
        return False


def remember_verified(*, credential_id: object, secret_digest: str, secret: str) -> None:
    """Record a successful check.  Call only after the digest verified the secret."""

    try:
        backend = _backend()
        key = _verified_key(credential_id=credential_id, secret_digest=secret_digest, secret=secret)
        raw = _raw_client_and_keys(backend, [key])
        if raw is not None:
            client, (namespaced,) = raw
            client.set(namespaced, 1, ex=VERIFIED_TTL_SECONDS)
            return
        backend.set(key, 1, VERIFIED_TTL_SECONDS)
    except CounterUnavailable:
        return
    except Exception as error:
        _outage("set", error)


def _set_marker(key: str, ttl: int) -> None:
    try:
        backend = _backend()
        raw = _raw_client_and_keys(backend, [key])
        if raw is not None:
            client, (namespaced,) = raw
            client.set(namespaced, 1, ex=ttl)
            return
        backend.set(key, 1, ttl)
    except CounterUnavailable:
        return
    except Exception as error:
        _outage("fence", error)


def note_credential_created(*, prefix: str) -> None:
    """Mark a newly minted prefix so a lagging standby falls back to primary."""

    _set_marker(_created_prefix_key(prefix), FENCE_TTL_SECONDS)


def fence_credential_prefix(*, prefix: str) -> None:
    """Fence a rotated or revoked credential prefix onto primary reads."""

    _set_marker(_fence_prefix_key(prefix), FENCE_TTL_SECONDS)


def fence_principal(*, principal_id: object) -> None:
    """Fence a mutated principal onto primary reads until standbys catch up."""

    _set_marker(_fence_principal_key(principal_id), FENCE_TTL_SECONDS)


def claim_last_used_write(*, credential_id: object, last_used_timestamp: int) -> bool:
    """Coalesce concurrent ``last_used_at`` primary updates for the same stamp."""

    try:
        backend = _backend()
    except CounterUnavailable:
        return True
    key = _used_claim_key(credential_id, last_used_timestamp)
    try:
        raw = _raw_client_and_keys(backend, [key])
        if raw is not None:
            client, (namespaced,) = raw
            return bool(client.set(namespaced, 1, ex=LAST_USED_CLAIM_TTL_SECONDS, nx=True))
        return bool(backend.add(key, 1, LAST_USED_CLAIM_TTL_SECONDS))
    except Exception as error:
        _outage("claim_used", error)
        return True


def check_unknown_prefix(
    *,
    prefix: str,
    adaptive_name: str,
    check_created: bool,
    adaptive_limit: int,
    window_seconds: int,
    now: float | None = None,
) -> tuple[bool, int, bool]:
    """Check ``created`` marker and reserve an adaptive failure slot in 1 ``EVAL``.

    Returns ``(created_on_primary, failures, admitted)``.
    """

    backend = _backend()
    bucket, _ = window(window_seconds, now)
    created_key = _created_prefix_key(prefix)
    adaptive_key = _counter_key(adaptive_name, bucket)
    ttl = window_seconds + 5
    try:
        raw = _raw_client_and_keys(backend, [created_key, adaptive_key])
        if raw is not None:
            client, namespaced = raw
            result = client.eval(
                _UNKNOWN_PREFIX_SCRIPT,
                2,
                *namespaced,
                1 if check_created else 0,
                int(ttl),
                int(adaptive_limit),
            )
            return bool(int(result[0])), int(result[1]), bool(int(result[2]))
        if check_created and backend.get(created_key) == 1:
            return True, 0, True
        total, admitted = _locmem_reserve(
            backend,
            adaptive_key,
            1,
            ttl=ttl,
            limit=adaptive_limit,
        )
        return False, total, admitted
    except CounterUnavailable:
        raise
    except Exception as error:
        raise _outage("unknown_prefix", error) from error


def check_auth_and_admit(
    *,
    prefix: str,
    principal_id: object,
    credential_id: object,
    secret_digest: str,
    secret: str,
    adaptive_name: str,
    adaptive_limit: int,
    check_fence: bool,
    admit_name: str | None = None,
    admit_cost: int = 0,
    admit_limit: int = 0,
    window_seconds: int = 60,
    now: float | None = None,
) -> AuthCheckResult:
    """Check standby fences, verified secret marker, and rate budget in 1 ``EVAL``."""

    backend = _backend()
    bucket, _ = window(window_seconds, now)
    ttl = window_seconds + 5
    fence_prefix = _fence_prefix_key(prefix)
    fence_principal_k = _fence_principal_key(principal_id)
    verified_k = _verified_key(
        credential_id=credential_id,
        secret_digest=secret_digest,
        secret=secret,
    )
    adaptive_k = _counter_key(adaptive_name, bucket)
    do_admit = admit_name is not None and admit_cost > 0 and admit_limit > 0
    admit_k = _counter_key(admit_name, bucket) if admit_name is not None else _UNUSED_KEY
    try:
        raw = _raw_client_and_keys(
            backend,
            [fence_prefix, fence_principal_k, verified_k, adaptive_k, admit_k],
        )
        if raw is not None:
            client, namespaced = raw
            result = client.eval(
                _AUTH_CHECK_SCRIPT,
                5,
                *namespaced,
                1 if check_fence else 0,
                int(ttl),
                int(adaptive_limit),
                1 if do_admit else 0,
                int(admit_cost),
                int(ttl),
                int(admit_limit),
            )
            return AuthCheckResult(
                status=AuthCheckStatus(int(result[0])),
                total=int(result[1]),
                admitted=bool(int(result[2])),
            )
        if check_fence and (backend.get(fence_prefix) == 1 or backend.get(fence_principal_k) == 1):
            return AuthCheckResult(AuthCheckStatus.FENCED, 0, False)
        if backend.get(verified_k) == 1:
            if do_admit:
                total, admitted = _locmem_reserve(
                    backend,
                    admit_k,
                    admit_cost,
                    ttl=ttl,
                    limit=admit_limit,
                )
                if not admitted:
                    return AuthCheckResult(AuthCheckStatus.VERIFIED_ADMIT_LIMITED, total, False)
                return AuthCheckResult(AuthCheckStatus.VERIFIED, total, True)
            return AuthCheckResult(AuthCheckStatus.VERIFIED, 0, False)
        failures, allowed = _locmem_reserve(
            backend,
            adaptive_k,
            1,
            ttl=ttl,
            limit=adaptive_limit,
        )
        if not allowed:
            return AuthCheckResult(AuthCheckStatus.ADAPTIVE_LIMITED, failures, False)
        return AuthCheckResult(AuthCheckStatus.NEED_VERIFY, failures, False)
    except CounterUnavailable:
        raise
    except Exception as error:
        raise _outage("auth_check", error) from error


def finish_verified_and_admit(
    *,
    credential_id: object,
    secret_digest: str,
    secret: str,
    adaptive_name: str,
    admit_name: str | None = None,
    admit_cost: int = 0,
    admit_limit: int = 0,
    window_seconds: int = 60,
    now: float | None = None,
) -> tuple[bool, int]:
    """Refund the adaptive slot, remember verified secret, and admit in 1 ``EVAL``."""

    backend = _backend()
    bucket, _ = window(window_seconds, now)
    ttl = window_seconds + 5
    adaptive_k = _counter_key(adaptive_name, bucket)
    verified_k = _verified_key(
        credential_id=credential_id,
        secret_digest=secret_digest,
        secret=secret,
    )
    do_admit = admit_name is not None and admit_cost > 0 and admit_limit > 0
    admit_k = _counter_key(admit_name, bucket) if admit_name is not None else _UNUSED_KEY
    try:
        raw = _raw_client_and_keys(backend, [adaptive_k, verified_k, admit_k])
        if raw is not None:
            client, namespaced = raw
            result = client.eval(
                _AUTH_FINISH_SCRIPT,
                3,
                *namespaced,
                int(VERIFIED_TTL_SECONDS),
                1 if do_admit else 0,
                int(admit_cost),
                int(ttl),
                int(admit_limit),
            )
            return bool(int(result[0])), int(result[1])
        try:
            backend.decr(adaptive_k, 1)
        except ValueError:
            pass
        backend.set(verified_k, 1, VERIFIED_TTL_SECONDS)
        if do_admit:
            total, admitted = _locmem_reserve(
                backend,
                admit_k,
                admit_cost,
                ttl=ttl,
                limit=admit_limit,
            )
            return admitted, total
        return True, 0
    except CounterUnavailable:
        if not do_admit:
            return True, 0
        raise
    except Exception as error:
        err = _outage("auth_finish", error)
        if not do_admit:
            return True, 0
        raise err from error
