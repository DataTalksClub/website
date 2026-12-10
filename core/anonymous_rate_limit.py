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

The client is ``CloudFront-Viewer-Address`` when CloudFront forwards it, else
``True-Client-IP``, else ``X-Forwarded-For`` (second hop from the right, or
the only one); the access log's ``vip=`` names which one was used.  ``REMOTE_ADDR`` is
the proxy here, not the visitor.  The counter lives in the shared default
cache (Redis in production) in a fixed window; a cache outage admits.

Route-wide entry budget (intake 2a615bbd): the per-client counter barely bites
when the app sees only a CloudFront address (``vip=xff1``) and a harvester
spreads one walk over many edge addresses.  Anonymous requests to one
learner's score breakdown (``.../leaderboard/<enrollment_id>/``) therefore
also share one counter for the whole route, independent of any address
(``ANONYMOUS_LEADERBOARD_ENTRY_RATE``, 2 per minute).  Over it the reply
is the same 429 with ``Retry-After``; signed-in members never reach either
counter, and a cache outage admits.

A refused request is logged with ``pcache=limited`` (intake 14588913): this
middleware answers before the page-cache middleware labels the request.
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

#: One learner's score breakdown, the page a harvester walks (intake 2a615bbd).
ENTRY_PATH = re.compile(r"^/courses/[^/]+/(?:[^/]+/)?leaderboard/\d+/?$")

#: Anonymous breakdown renders admitted per window for the whole route, all
#: clients together (at most 120 an hour).  Replayed against the 9 Dec 2026
#: log, 10 per 10 s would have refused 26% of that day's renders and 10% in
#: its quietest hours, because the harvester also walks steadily between its
#: bursts.  4 per minute admitted 99-154 an hour on 10 Dec, only 34% below the
#: quiet 05Z hour of 9 Dec (210); 2 per minute halves that.  A reader opens one
#: or two records, and a refused one is told when to retry (under a minute).
DEFAULT_ENTRY_LIMIT = 2
DEFAULT_ENTRY_WINDOW_SECONDS = 60
_ENTRY_KEY = "anon-rate:leaderboard-entry:route"


def _limit() -> tuple[int, int]:
    limit, window = getattr(
        settings, "ANONYMOUS_LEADERBOARD_RATE", (DEFAULT_LIMIT, DEFAULT_WINDOW_SECONDS)
    )
    return int(limit), int(window)


#: Access-log label naming which header gave the client address (never the address).
IDENTITY_SOURCE_ENVIRON_KEY = "dtc.vip"


def _client_address(request: HttpRequest) -> tuple[str, str]:
    """``(address, source)``: the visitor's address and which header carried it.

    ``CloudFront-Viewer-Address`` (``ip:port``, set by CloudFront when the
    origin request policy forwards it) cannot be spoofed by the viewer.  The
    proxy in front of gunicorn does not trust forwarded headers, so
    ``X-Forwarded-For`` may hold only the CloudFront edge address; it is the
    fallback, second from the right when the chain has two or more hops.
    """

    viewer = request.META.get("HTTP_CLOUDFRONT_VIEWER_ADDRESS", "").strip()
    if viewer:
        host = viewer.rsplit(":", 1)[0]  # "ip:port", IPv6 too
        return host.strip("[]"), "cfva"
    true_client = request.META.get("HTTP_TRUE_CLIENT_IP", "").strip()
    if true_client:
        return true_client, "tcip"
    forwarded = [
        part.strip()
        for part in request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")
        if part.strip()
    ]
    if len(forwarded) >= 2:
        return forwarded[-2], "xff2"
    if forwarded:
        return forwarded[0], "xff1"
    return request.META.get("REMOTE_ADDR", ""), "remote"


def client_identity(request: HttpRequest) -> str:
    """A stable, hashed identity for the visitor; empty when there is none."""

    address, source = _client_address(request)
    request.META[IDENTITY_SOURCE_ENVIRON_KEY] = source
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


def _entry_limit() -> tuple[int, int]:
    limit, window = getattr(
        settings,
        "ANONYMOUS_LEADERBOARD_ENTRY_RATE",
        (DEFAULT_ENTRY_LIMIT, DEFAULT_ENTRY_WINDOW_SECONDS),
    )
    return int(limit), int(window)


def admit(identity: str, *, now: float | None = None) -> int | None:
    """Count one request; ``None`` admits, else the seconds until the window resets."""

    limit, window = _limit()
    return _count(f"{_KEY_PREFIX}:{identity}", limit, window, now)


def admit_entry(*, now: float | None = None) -> int | None:
    """Count one anonymous breakdown request against the route-wide budget.

    Not keyed by any client address, so it holds behind CloudFront.  ``None``
    admits, else the seconds until the window resets.
    """

    limit, window = _entry_limit()
    return _count(_ENTRY_KEY, limit, window, now)


def _count(prefix: str, limit: int, window: int, now: float | None) -> int | None:
    moment = time.time() if now is None else now
    bucket = int(moment // window)
    key = f"{prefix}:{bucket}"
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
            if retry_after is None and ENTRY_PATH.match(request.path_info):
                retry_after = admit_entry()
            if retry_after is not None:
                from core.access_log_context import PAGE_CACHE_ENVIRON_KEY

                # Refused before the page cache runs; label it so the access log
                # never shows a routed anonymous request without a pcache value.
                request.META[PAGE_CACHE_ENVIRON_KEY] = "limited"
                return too_many_requests(retry_after)
        return self.get_response(request)
