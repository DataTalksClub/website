"""Per-client limit on anonymous leaderboard URLs (intake 9da950e8).

A client with a Chrome user agent walks the public leaderboards and opens
every learner's score breakdown (``/courses/<course>/<cohort>/leaderboard/<id>/``)
in bursts of several per second, ignoring ``robots.txt``; another walked the
same URLs without the trailing slash and collected hundreds of 404s an hour.
Each first visit is a cold render.  This middleware caps how many anonymous
leaderboard requests one client may make per window and answers the rest with
``429 Too Many Requests`` and ``Retry-After``.

Who is never limited: any request carrying a session cookie, a credential
header or a non-anonymous cookie (``core.middleware._is_credential_bearing_request``),
so a signed-in learner paging through the leaderboard is never refused and the
check costs no database read for them either.  Every other path is untouched.

The client is the hop CloudFront appended to ``X-Forwarded-For`` (the viewer
address, second from the right once the proxy in front of gunicorn appends
the CloudFront edge; the only entry when there is one).  ``REMOTE_ADDR`` is
the proxy here, not the visitor.  The counter lives in the shared default
cache (Redis in production) in a fixed window; a cache outage admits.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from typing import Any

from django.conf import settings
from django.core.cache import caches
from django.http import HttpRequest, HttpResponse

logger = logging.getLogger(__name__)

#: ``/courses/<course>/leaderboard...`` and ``/courses/<course>/<cohort>/leaderboard...``,
#: with or without a trailing slash or enrollment id.
LEADERBOARD_PATH = re.compile(r"^/courses/[^/]+/(?:[^/]+/)?leaderboard(?:/|$)")

#: Requests one anonymous client may make to leaderboard URLs per window.  A
#: reader opening a leaderboard and a handful of records stays far below it.
DEFAULT_LIMIT = 30
DEFAULT_WINDOW_SECONDS = 60
_KEY_PREFIX = "anon-rate:leaderboard"


def _limit() -> tuple[int, int]:
    limit, window = getattr(
        settings, "ANONYMOUS_LEADERBOARD_RATE", (DEFAULT_LIMIT, DEFAULT_WINDOW_SECONDS)
    )
    return int(limit), int(window)


def client_identity(request: HttpRequest) -> str:
    """A stable, hashed identity for the visitor; empty when there is none."""

    forwarded = [
        part.strip()
        for part in request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")
        if part.strip()
    ]
    if len(forwarded) >= 2:
        address = forwarded[-2]
    elif forwarded:
        address = forwarded[0]
    else:
        address = request.META.get("REMOTE_ADDR", "")
    if not address:
        return ""
    # Never keep a raw address as a cache key.
    return hashlib.sha256(f"dtc-anon-rate:{address}".encode()).hexdigest()[:32]


def _is_limited_request(request: HttpRequest) -> bool:
    if request.method not in {"GET", "HEAD"}:
        return False
    if not LEADERBOARD_PATH.match(request.path_info):
        return False
    from core.middleware import _is_credential_bearing_request

    return not _is_credential_bearing_request(request)


def admit(identity: str, *, now: float | None = None) -> int | None:
    """Count one request; ``None`` admits, else the seconds until the window resets."""

    limit, window = _limit()
    moment = time.time() if now is None else now
    bucket = int(moment // window)
    key = f"{_KEY_PREFIX}:{identity}:{bucket}"
    backend = caches["default"]
    try:
        if backend.add(key, 1, window + 5):
            count = 1
        else:
            count = int(backend.incr(key))
    except Exception:  # A cache outage never refuses a reader.
        logger.warning("anonymous leaderboard rate check failed", exc_info=True)
        return None
    if count <= limit:
        return None
    return max(1, int((bucket + 1) * window - moment) + 1)


def too_many_requests(retry_after: int) -> HttpResponse:
    response = HttpResponse(
        "Too many requests. Please slow down.\n",
        status=429,
        content_type="text/plain; charset=utf-8",
    )
    response["Retry-After"] = str(retry_after)
    response["Cache-Control"] = "no-store"
    return response


class AnonymousLeaderboardRateLimitMiddleware:
    """Answer an anonymous client over its leaderboard budget with 429."""

    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if _is_limited_request(request):
            identity = client_identity(request)
            retry_after = admit(identity) if identity else None
            if retry_after is not None:
                return too_many_requests(retry_after)
        return self.get_response(request)
