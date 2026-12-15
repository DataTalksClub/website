"""Private HTTP remains authoritative. Redis transports only opaque invalidations."""

from __future__ import annotations

from collections.abc import Callable
from functools import lru_cache

from django.conf import settings
from django.db import transaction
from django.utils.crypto import salted_hmac
from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from .relay import CHANNEL


def _topic(session_pk: object) -> str:
    return salted_hmac("event_qna.change.v1", str(session_pk), algorithm="sha256").hexdigest()


def socket_path(session_pk: object) -> str | None:
    if settings.QNA_WEBSOCKETS_ENABLED and settings.QNA_REDIS_URL:
        return f"/ws/qna/{_topic(session_pk)}/"
    return None


@lru_cache(maxsize=1)
def _publisher(url: str) -> Redis:
    return Redis.from_url(
        url, socket_connect_timeout=0.25, socket_timeout=0.25, retry=Retry(NoBackoff(), 0)
    )


def notify_after_commit(session_pk: object, invalidate: Callable[[], None]) -> None:
    """Never announce a rolled-back revision or fail a write if Redis is down."""

    if not settings.QNA_WEBSOCKETS_ENABLED or not settings.QNA_REDIS_URL:
        return

    # A concurrent reader can rewarm the old snapshot before commit. Remove
    # it again before notifying. Autocommit has already invalidated it.
    recheck = transaction.get_connection().in_atomic_block

    def publish() -> None:
        if recheck:
            invalidate()
        try:
            _publisher(settings.QNA_REDIS_URL).publish(CHANNEL, _topic(session_pk))
        except Exception:
            # Clients periodically reconcile over HTTP even while connected.
            pass

    transaction.on_commit(publish)
