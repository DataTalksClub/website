"""Per-identity admission for Slack website mutations.

Uses an atomic Redis Lua fixed-window counter on ``CACHES["default"]`` when
Redis is configured (0 primary-DB round trips), with a fail-closed fallback to
the PostgreSQL ``ActionBucket`` upsert when Redis is unavailable or not
configured (including tests and explicit ``now`` callers).
"""

import hashlib
import logging
import math
from datetime import UTC, timedelta
from functools import wraps
from typing import Any

from community_base.jobs import schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler
from django.core.cache import caches
from django.db import DatabaseError, connection, router
from django.http import HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from core.db_router import _wrote_in_request

from .models import ActionBucket

logger = logging.getLogger(__name__)

LIMIT = 30
WINDOW_SECONDS = 60
#: Counters idle this long are purged by the worker (``purge_expired``).
RETENTION = timedelta(days=1)
PURGE_HANDLER = "slack_access.rate-limit-purge"
PURGE_SCHEDULE = "slack_access.rate-limit-purge"

#: Atomic fixed-window counter matching ``ActionBucket`` semantics:
#: a window older than ``WINDOW_SECONDS`` restarts at 1; a full window denies
#: without extending ``started`` (``hits`` parks at ``LIMIT + 1``).
_REDIS_ADMIT_SCRIPT = """
local cur = tonumber(ARGV[1])
local win = tonumber(ARGV[2])
local lim = tonumber(ARGV[3])
local ttl = tonumber(ARGV[4])
local data = redis.call('HMGET', KEYS[1], 'started', 'hits')
local started = tonumber(data[1])
local hits = tonumber(data[2])
if (not started) or (started <= cur - win) then
  started = cur
  hits = 1
elseif hits >= lim then
  hits = lim + 1
else
  hits = hits + 1
end
redis.call('HSET', KEYS[1], 'started', started, 'hits', hits)
redis.call('EXPIRE', KEYS[1], ttl)
return {hits, started}
"""


def _raw_redis_client_and_key(subject: str) -> tuple[Any, str] | None:
    """Return ``(redis_client, namespaced_key)`` if ``CACHES["default"]`` is Redis-backed."""
    backend = caches["default"]
    get_client = getattr(getattr(backend, "_cache", None), "get_client", None)
    if get_client is None:
        return None
    namespaced = backend.make_and_validate_key(f"slack-access:rl:{subject}")
    return get_client(namespaced, write=True), namespaced


def _admit_redis(subject: str, current) -> bool:
    """Try atomic Redis admission. Return ``True`` if handled, ``False`` to fall back to DB."""
    raw = _raw_redis_client_and_key(subject)
    if raw is None:
        return False
    client, key = raw
    now_ms = int(current.timestamp() * 1000)
    win_ms = WINDOW_SECONDS * 1000
    try:
        hits, started_ms = client.eval(
            _REDIS_ADMIT_SCRIPT, 1, key, now_ms, win_ms, LIMIT, WINDOW_SECONDS + 5
        )
    except Exception:
        logger.warning(
            "slack_access.rate_limits redis admit failed; falling back to database",
            exc_info=True,
        )
        return False
    hits = int(hits)
    started_ms = int(started_ms)
    if hits > LIMIT:
        remaining = (started_ms + win_ms - now_ms) / 1000.0
        raise AdmissionDenied(math.ceil(remaining))
    return True


class AdmissionDenied(RuntimeError):
    def __init__(self, retry_after):
        self.retry_after = max(1, min(WINDOW_SECONDS, retry_after))


def _aware(value):
    # SQLite hands RETURNING datetimes back as text; PostgreSQL as datetimes.
    if isinstance(value, str):
        value = parse_datetime(value)
    if value is not None and timezone.is_naive(value):
        value = timezone.make_aware(value, UTC)
    return value


def admit(user_id, *, now=None):
    """Count one Slack mutation for ``user_id``; raise ``AdmissionDenied`` over the limit.

    One autocommit statement, a portable ``INSERT ... ON CONFLICT DO UPDATE
    ... RETURNING``, instead of a transaction of ten round trips (intake
    1c6399a0).  The upsert's row lock is the write fence; concurrent requests
    for one subject serialize on it as before.  Same window and limit: a
    window older than ``WINDOW_SECONDS`` restarts at this hit; a full window
    denies without counting (``hits`` parks at ``LIMIT + 1``).  Retention of
    other subjects' stale rows is ``purge_expired``, run by the worker's
    schedule, not by the request (intake 7e1c92f6).
    """

    current = now or timezone.now()
    subject = hashlib.sha256(f"slack-access:user:{user_id}".encode()).hexdigest()
    if now is None and _admit_redis(subject, current):
        return
    ops = connection.ops
    table = ops.quote_name(ActionBucket._meta.db_table)
    expired_at = ops.adapt_datetimefield_value(current - timedelta(seconds=WINDOW_SECONDS))
    started = ops.adapt_datetimefield_value(current)
    upsert = (
        f"INSERT INTO {table} (subject_hash, window_started_at, hits, revision) "
        "VALUES (%s, %s, 1, 1) "
        "ON CONFLICT (subject_hash) DO UPDATE SET "
        f"window_started_at = CASE WHEN {table}.window_started_at <= %s "
        f"THEN excluded.window_started_at ELSE {table}.window_started_at END, "
        f"hits = CASE WHEN {table}.window_started_at <= %s THEN 1 "
        f"WHEN {table}.hits >= %s THEN %s ELSE {table}.hits + 1 END, "
        f"revision = {table}.revision + 1 "
        "RETURNING hits, window_started_at"
    )
    params = [subject, started, expired_at, expired_at, LIMIT, LIMIT + 1]
    # Nothing in the request reads ActionBucket after admit(), so this rate
    # counter write must not pin subsequent pre-write or error-render reads
    # (e.g. POST /slack?join=1) to the remote primary. Any real domain write
    # later in the request still sets _wrote_in_request as normal.
    prior_wrote = _wrote_in_request.get()
    try:
        with connection.cursor() as cursor:
            cursor.execute(upsert, params)
            hits, window_started_at = cursor.fetchone()
    finally:
        if not prior_wrote:
            _wrote_in_request.set(False)
    if hits > LIMIT:
        remaining = (
            _aware(window_started_at) + timedelta(seconds=WINDOW_SECONDS) - current
        ).total_seconds()
        raise AdmissionDenied(math.ceil(remaining))


def purge_expired(*, now=None):
    """Delete counters idle for a day; returns how many rows went.

    Only current counters matter, so retention stays bounded without keeping a
    person's action history.  A purged subject's next hit simply starts a new
    window, exactly as a stale row would have.
    """

    from django.conf import settings as django_settings
    from django.db import connections

    current = now or timezone.now()
    cutoff = current - RETENTION
    if "replica" in django_settings.DATABASES and not connections["default"].in_atomic_block:
        if not ActionBucket.objects.using("replica").filter(window_started_at__lt=cutoff).exists():
            return 0
    return ActionBucket.objects.filter(window_started_at__lt=cutoff)._raw_delete(
        router.db_for_write(ActionBucket)
    )


@register_handler(PURGE_HANDLER)
def run_purge_expired(context: JobContext, payload: JobPayload) -> None:
    del context, payload
    purge_expired()


# Hourly on the worker (``WORKER_LOCAL_SCHEDULES``), off the request path.
schedule(PURGE_HANDLER, cron="17 * * * *", payload={}, name=PURGE_SCHEDULE)


def business_rate(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if request.method == "POST" and request.user.is_authenticated:
            try:
                admit(request.user.pk)
            except AdmissionDenied as error:
                response = HttpResponse(
                    "Too many Slack access requests. Please try again shortly.", status=429
                )
                response["Retry-After"] = str(error.retry_after)
                return response
            except DatabaseError:
                response = HttpResponse(
                    "Slack access is temporarily unavailable. Please try again.", status=503
                )
                response["Retry-After"] = "60"
                return response
        return view(request, *args, **kwargs)

    return wrapped
