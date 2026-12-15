"""Publish committed room hints and sealed public question previews for Present."""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Callable
from functools import lru_cache
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils.crypto import salted_hmac
from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from .relay import CHANNEL, PREVIEW_CHANNEL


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


def presenter_key(session_pk: object) -> str:
    """Distinct from the path token. Only the private Present page gets this key."""
    return salted_hmac("event_qna.present.v1", str(session_pk), algorithm="sha256").hexdigest()


def _seal(session_pk: object, preview: dict[str, Any]) -> str:
    nonce = os.urandom(12)
    key = bytes.fromhex(presenter_key(session_pk))
    data = json.dumps(preview, ensure_ascii=False, separators=(",", ":")).encode()
    return base64.b64encode(nonce + AESGCM(key).encrypt(nonce, data, None)).decode("ascii")


# Django's former string mapping is pickled. Fall back to Django to read
# those keys during a rolling upgrade. Never decode a Redis value as code.
_INVALIDATE_AND_PUBLISH = """
local id = redis.call('GET', KEYS[1])
if id then
    if not string.match(id, '^[0-9]+$') then return -1 end
    redis.call('DEL', ARGV[1] .. id)
end
return redis.call('PUBLISH', ARGV[2], ARGV[3])
"""


def publish_committed_preview(
    session_pk: object, preview: dict[str, Any], mapping: str, state_prefix: str
) -> bool:
    """Invalidate the mapped snapshot before publishing in one Redis call.

    Only combine operations for the same store and an already committed write.
    """
    default = settings.CACHES["default"]
    if (
        not settings.QNA_WEBSOCKETS_ENABLED
        or not settings.QNA_REDIS_URL
        or default["BACKEND"] != "core.cache_backends.FailOpenRedisCache"
        or default.get("LOCATION") != settings.QNA_REDIS_URL
        or default.get("KEY_FUNCTION")
        or not transaction.get_autocommit()
    ):
        return False
    try:
        sealed = _seal(session_pk, preview)
        if len(sealed) > 16384:
            return False
        topic = _topic(session_pk)
        publisher = _publisher(settings.QNA_REDIS_URL)
        subscribers = publisher.eval(
            _INVALIDATE_AND_PUBLISH,
            1,
            cache.make_key(mapping),
            cache.make_key(state_prefix),
            PREVIEW_CHANNEL,
            topic + ":" + sealed,
        )
        if subscribers == -1:
            return False
        if not subscribers:
            publisher.publish(CHANNEL, topic)
        return True
    except Exception:
        # Use the normal invalidation and hint path on a Redis error.
        return False


def notify_after_commit(
    session_pk: object, invalidate: Callable[[], None], *, preview: dict[str, Any] | None = None
) -> None:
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
            publisher = _publisher(settings.QNA_REDIS_URL)
            topic = _topic(session_pk)
            if preview is not None:
                try:
                    sealed = _seal(session_pk, preview)
                    if len(sealed) <= 16384 and publisher.publish(
                        PREVIEW_CHANNEL, topic + ":" + sealed
                    ):
                        return
                except Exception:
                    pass
            # A pre-upgrade relay subscribes only to ordinary hints.
            publisher.publish(CHANNEL, topic)
        except Exception:
            # Clients periodically reconcile over HTTP even while connected.
            pass

    transaction.on_commit(publish)
