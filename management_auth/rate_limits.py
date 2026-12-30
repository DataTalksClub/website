from __future__ import annotations

import hashlib
import math
from collections.abc import Callable

from django.db import DatabaseError, transaction
from django.db.models import F, Sum
from django.utils import timezone

from . import rate_counters
from .constants import (
    ADAPTIVE_RATE_LIMIT,
    MAX_RATE_COST,
    MIN_RATE_COST,
    RATE_WINDOW,
    READ_RATE_LIMIT,
    WRITE_RATE_LIMIT,
)
from .models import APIPrincipal, APIRateAdmission, APIRateSubject


class RateLimitExceeded(RuntimeError):
    def __init__(self, retry_after: int) -> None:
        self.retry_after = max(1, min(60, retry_after))
        super().__init__("management API rate limit exceeded")


class RateLimitUnavailable(RuntimeError):
    pass


def _serialize_subject(*, subject_hash: str, cost_class: str, using: str) -> None:
    """Acquire a transaction-scoped write fence using only portable ORM operations."""

    subject, _ = APIRateSubject.objects.using(using).get_or_create(
        subject_hash=subject_hash,
        cost_class=cost_class,
    )
    APIRateSubject.objects.using(using).filter(pk=subject.pk).update(revision=F("revision") + 1)


def _subject_hash(kind: str, subject: str) -> str:
    digest = hashlib.sha256()
    digest.update(b"dtc:management-rate-subject:v1\0")
    digest.update(kind.encode("ascii"))
    digest.update(b"\0")
    digest.update(subject.encode("ascii"))
    return digest.hexdigest()


def principal_counter_name(cost_class: str, principal_id: object) -> str:
    return f"{cost_class}:{_subject_hash('principal', str(principal_id))}"


def adaptive_counter_name(prefix: str) -> str:
    return f"adaptive:{_subject_hash('invalid-prefix', prefix)}"


def limit_for_cost_class(cost_class: str) -> int:
    return _limit_for(cost_class)


def rate_window_seconds() -> int:
    return _window_seconds()


def admit(
    *,
    cost_class: str,
    cost: int,
    principal: APIPrincipal | None = None,
    invalid_prefix: str | None = None,
    now=None,
    using: str = "default",
) -> None:
    if not MIN_RATE_COST <= cost <= MAX_RATE_COST:
        raise ValueError("rate cost must be between 1 and 10")
    if (principal is None) == (invalid_prefix is None):
        raise ValueError("exactly one rate subject is required")
    if cost_class == APIRateAdmission.CostClass.READ:
        limit = READ_RATE_LIMIT
    elif cost_class == APIRateAdmission.CostClass.WRITE:
        limit = WRITE_RATE_LIMIT
    elif cost_class == APIRateAdmission.CostClass.ADAPTIVE:
        limit = ADAPTIVE_RATE_LIMIT
    else:
        raise ValueError("unknown rate cost class")

    if principal is not None:
        subject = str(principal.id)
        subject_hash = _subject_hash("principal", subject)
    else:
        subject = invalid_prefix or ""
        subject_hash = _subject_hash("invalid-prefix", subject)
    admitted_at = now or timezone.now()
    cutoff = admitted_at - RATE_WINDOW

    try:
        with transaction.atomic(using=using):
            _serialize_subject(
                subject_hash=subject_hash,
                cost_class=cost_class,
                using=using,
            )
            current = (
                APIRateAdmission.objects.using(using)
                .filter(
                    subject_hash=subject_hash,
                    cost_class=cost_class,
                    created_at__gt=cutoff,
                )
                .aggregate(total=Sum("cost"))["total"]
                or 0
            )
            if current + cost > limit:
                oldest = (
                    APIRateAdmission.objects.using(using)
                    .filter(
                        subject_hash=subject_hash,
                        cost_class=cost_class,
                        created_at__gt=cutoff,
                    )
                    .order_by("created_at")
                    .values_list("created_at", flat=True)
                    .first()
                )
                retry_after = 60
                if oldest is not None:
                    retry_after = math.ceil((oldest + RATE_WINDOW - admitted_at).total_seconds())
                raise RateLimitExceeded(retry_after)
            APIRateAdmission.objects.using(using).create(
                principal=principal,
                subject_hash=subject_hash,
                cost_class=cost_class,
                cost=cost,
                created_at=admitted_at,
            )
    except RateLimitExceeded:
        raise
    except DatabaseError as error:
        raise RateLimitUnavailable("management API rate storage is unavailable") from error


def _limit_for(cost_class: str) -> int:
    if cost_class == APIRateAdmission.CostClass.READ:
        return READ_RATE_LIMIT
    if cost_class == APIRateAdmission.CostClass.WRITE:
        return WRITE_RATE_LIMIT
    if cost_class == APIRateAdmission.CostClass.ADAPTIVE:
        return ADAPTIVE_RATE_LIMIT
    raise ValueError("unknown rate cost class")


def _window_seconds() -> int:
    return int(RATE_WINDOW.total_seconds())


def admit_management(
    *,
    cost_class: str,
    cost: int,
    principal: APIPrincipal,
    now=None,
) -> None:
    """Admit one management API call against its principal's budget.

    Counts in the shared ``management_rate`` cache (one Redis ``EVAL``, no
    database statement); while that cache is unavailable the durable
    :func:`admit` takes over, so the limit never silently disappears.
    """

    if not MIN_RATE_COST <= cost <= MAX_RATE_COST:
        raise ValueError("rate cost must be between 1 and 10")
    limit = _limit_for(cost_class)
    name = principal_counter_name(cost_class, principal.id)
    moment = now.timestamp() if now is not None else None
    seconds = _window_seconds()
    try:
        _, admitted = rate_counters.reserve(
            name,
            cost,
            limit=limit,
            window_seconds=seconds,
            now=moment,
        )
    except rate_counters.CounterUnavailable:
        admit(cost_class=cost_class, cost=cost, principal=principal, now=now)
        return
    if not admitted:
        raise RateLimitExceeded(rate_counters.window(seconds, moment)[1])


def verify_with_adaptive_limit(
    *,
    prefix: str,
    verifier: Callable[[], bool],
    now=None,
    using: str = "default",
) -> bool:
    """Run ``verifier`` unless ``prefix`` already failed too often this window.

    A slot is reserved before the digest runs and given back when it
    verifies, so concurrent wrong secrets cannot overshoot the limit.  No
    database row lock or transaction is held while the digest runs.  While
    the shared cache is unavailable the durable database limiter is used.
    """

    name = adaptive_counter_name(prefix)
    moment = now.timestamp() if now is not None else None
    seconds = _window_seconds()
    try:
        _, allowed = rate_counters.reserve(
            name,
            1,
            limit=ADAPTIVE_RATE_LIMIT,
            window_seconds=seconds,
            now=moment,
        )
    except rate_counters.CounterUnavailable:
        return _verify_with_durable_adaptive_limit(
            prefix=prefix, verifier=verifier, now=now, using=using
        )
    if not allowed:
        raise RateLimitExceeded(rate_counters.window(seconds, moment)[1])
    verified = verifier()
    if verified:
        rate_counters.subtract(name, 1, window_seconds=seconds, now=moment)
    return verified


def _durable_adaptive_retry_after(
    *, subject_hash: str, cutoff, admitted_at, using: str
) -> int | None:
    rows = APIRateAdmission.objects.using(using).filter(
        subject_hash=subject_hash,
        cost_class=APIRateAdmission.CostClass.ADAPTIVE,
        created_at__gt=cutoff,
    )
    failures = rows.aggregate(total=Sum("cost"))["total"] or 0
    if failures < ADAPTIVE_RATE_LIMIT:
        return None
    oldest = rows.order_by("created_at").values_list("created_at", flat=True).first()
    if oldest is None:
        return 60
    return math.ceil((oldest + RATE_WINDOW - admitted_at).total_seconds())


def _verify_with_durable_adaptive_limit(
    *,
    prefix: str,
    verifier: Callable[[], bool],
    now=None,
    using: str = "default",
) -> bool:
    admitted_at = now or timezone.now()
    cutoff = admitted_at - RATE_WINDOW
    subject_hash = _subject_hash("invalid-prefix", prefix)
    try:
        # Short fenced check; the digest runs after the transaction committed
        # so no row lock or pooled connection is held while it hashes.
        with transaction.atomic(using=using):
            _serialize_subject(
                subject_hash=subject_hash,
                cost_class=APIRateAdmission.CostClass.ADAPTIVE,
                using=using,
            )
            retry_after = _durable_adaptive_retry_after(
                subject_hash=subject_hash,
                cutoff=cutoff,
                admitted_at=admitted_at,
                using=using,
            )
        if retry_after is not None:
            raise RateLimitExceeded(retry_after)
        verified = verifier()
        if not verified:
            APIRateAdmission.objects.using(using).create(
                subject_hash=subject_hash,
                cost_class=APIRateAdmission.CostClass.ADAPTIVE,
                cost=1,
                created_at=admitted_at,
            )
        return verified
    except RateLimitExceeded:
        raise
    except DatabaseError as error:
        raise RateLimitUnavailable("management API rate storage is unavailable") from error
