"""Shared counters and verified-credential markers for the management API.

Intake cc786590: every management API call used to run seven statements on
the primary before its view (a row-locked rate-subject fence, a window sum and
an insert for the failed-secret limiter, the same again for admission) and a
1.2M-iteration PBKDF2 inside that transaction.  The counters now live in the
``management_rate`` cache (Redis in production, shared by every worker on both
replicas) in fixed windows, and a successful secret check is remembered for a
short time so repeated calls skip the hash.

Fail safe: the alias is a plain ``RedisCache``, so an outage raises here
instead of reading as an empty counter.  The caller then falls back to the
database limiter (``management_auth.rate_limits``): limits keep holding while
Redis is down, they just cost primary statements again.  After an outage the
cache is skipped for ``_OUTAGE_BACKOFF_SECONDS`` so a dead Redis does not add a
socket timeout to every call.

The verified marker never stores the presented secret or anything that lets
it be recovered: the cache key is an HMAC-SHA256 under a key derived from
``SECRET_KEY`` over the credential id, its stored digest and the secret, and
the value is a constant.  Only a successful check writes it.  Because the key
includes the stored digest and the credential row is still read on every
call, revocation, rotation and expiry take effect on the very next call.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from django.core.cache import caches
from django.utils.crypto import salted_hmac

from core.cache_backends import MANAGEMENT_RATE_CACHE_ALIAS

logger = logging.getLogger(__name__)

#: How long one successful secret check is trusted (seconds).
VERIFIED_TTL_SECONDS = 120
_VERIFIED_SALT = "dtc:management-auth:verified-secret:v1"
_VERIFIED_PREFIX = "verified"
_COUNTER_PREFIX = "count"
_OUTAGE_BACKOFF_SECONDS = 30.0
_unavailable_until = 0.0


class CounterUnavailable(RuntimeError):
    """The shared counter store could not be used; fall back to the database."""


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


def window(window_seconds: int, now: float | None = None) -> tuple[int, int]:
    """``(bucket, seconds_left)`` of the fixed window holding ``now``."""

    moment = time.time() if now is None else now
    bucket = int(moment // window_seconds)
    left = max(1, int((bucket + 1) * window_seconds - moment) + 1)
    return bucket, left


def _counter_key(name: str, bucket: int) -> str:
    return f"{_COUNTER_PREFIX}:{name}:{bucket}"


def add(name: str, amount: int, *, window_seconds: int, now: float | None = None) -> int:
    """Add ``amount`` to the counter of the current window and return its new total."""

    backend = _backend()
    bucket, _ = window(window_seconds, now)
    key = _counter_key(name, bucket)
    try:
        if backend.add(key, amount, window_seconds + 5):
            return amount
        try:
            return int(backend.incr(key, amount))
        except ValueError:
            # The window expired between ``add`` and ``incr``.
            if backend.add(key, amount, window_seconds + 5):
                return amount
            return int(backend.incr(key, amount))
    except CounterUnavailable:
        raise
    except Exception as error:
        raise _outage("add", error) from error


def subtract(name: str, amount: int, *, window_seconds: int, now: float | None = None) -> None:
    """Give back ``amount`` taken by :func:`add` in the same window (best effort)."""

    try:
        backend = _backend()
    except CounterUnavailable:
        return
    bucket, _ = window(window_seconds, now)
    try:
        backend.decr(_counter_key(name, bucket), amount)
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
        backend.set(key, 1, VERIFIED_TTL_SECONDS)
    except CounterUnavailable:
        return
    except Exception as error:
        _outage("set", error)
