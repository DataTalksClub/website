"""Database-backed per-identity admission for Slack website mutations."""

import hashlib
import math
from datetime import UTC, timedelta
from functools import wraps

from django.db import DatabaseError, connection
from django.http import HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import ActionBucket

LIMIT = 30
WINDOW_SECONDS = 60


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

    Two autocommit statements (the retention delete and one portable
    ``INSERT ... ON CONFLICT DO UPDATE ... RETURNING``) instead of a
    transaction of ten round trips (BEGIN, get_or_create in a savepoint, a
    write fence, a re-read, the save, the delete, COMMIT): each goes over
    WireGuard to the primary (intake 1c6399a0).  The upsert's row lock is
    the write fence; concurrent requests for one subject serialize on it as
    before.  Same window and limit: a window older than ``WINDOW_SECONDS``
    restarts at this hit; a full window denies without counting (``hits``
    parks at ``LIMIT + 1``).  The delete skips this subject, whose stale
    window the upsert itself restarts.
    """

    current = now or timezone.now()
    subject = hashlib.sha256(f"slack-access:user:{user_id}".encode()).hexdigest()
    ops = connection.ops
    table = ops.quote_name(ActionBucket._meta.db_table)
    expired_at = ops.adapt_datetimefield_value(current - timedelta(seconds=WINDOW_SECONDS))
    purge_before = ops.adapt_datetimefield_value(current - timedelta(days=1))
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
    with connection.cursor() as cursor:
        # Only current counters matter. Bound retention without retaining a
        # person's action history.
        cursor.execute(
            f"DELETE FROM {table} WHERE window_started_at < %s AND subject_hash <> %s",
            [purge_before, subject],
        )
        cursor.execute(upsert, params)
        hits, window_started_at = cursor.fetchone()
    if hits > LIMIT:
        remaining = (
            _aware(window_started_at) + timedelta(seconds=WINDOW_SECONDS) - current
        ).total_seconds()
        raise AdmissionDenied(math.ceil(remaining))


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
