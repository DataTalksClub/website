"""Fill the anonymous page cache for a new release before visitors ask for it.

Stored anonymous pages are keyed by the running release
(``core.page_cache._release_identity``), so every deploy starts with an empty
page cache.  On 8 Dec 2026 production deployed every 5-15 minutes, and the
long-tail anonymous pages -- shared lessons, podcast episodes and their
transcripts, each requested a few times an hour, often by crawlers walking
dozens of distinct paths in a minute -- were almost always the first request
of their release: 3,276 of 3,315 anonymous episode requests in three hours
were page-cache misses, rendered cold while competing with each other.

This module renders those pages once per release, in a separate low-priority
process started at gunicorn boot (``gunicorn.conf.py``), so the visitor's
request is a page-cache hit instead of a render.  The warm request is an
ordinary anonymous ``GET`` through the full middleware stack: no cookie, no
credential header, no query string.  It therefore stores exactly the entry
the first anonymous visitor's request would have stored, through the same
``AnonymousPageCacheMiddleware`` lookup and store rules -- a credentialed or
per-user response can never be produced here, and a token-bearing URL (such
as ``/events/registration/verify``) is never addressed: only canonical public
paths without a query are rendered.

What is warmed, in order:

1. the previous release's stored pages without a query (the pages visitors
   actually asked for within the last page TTL), read from the shared Redis
   backend's keys -- only on a backend that can list its keys;
2. every published shared lesson page;
3. every published podcast episode page and its transcript page;
4. every other URL of every sitemap family (intake a76a3764): books, people,
   wiki, docs, FAQ, events, courses, academy -- the whole surface a crawler
   walks.

Content-only pages are keyed by the render fingerprint, not the release
(``core.page_cache.RELEASE_STABLE_VIEWS``), so most of them are still stored
when a release boots.  Their stored copy may come from older Python, so the
warm re-renders each one whose entry names another release; visitors keep
being served the stored copy meanwhile.

One release is warmed by one process: replicas booting the same release race
for a short-lived claim in the shared backend and the losers exit.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

from django.conf import settings

from core import page_cache

logger = logging.getLogger(__name__)

#: How long one release's claim is held: long enough to cover a full warm run,
#: short enough that a crashed warm does not block a later boot for long.
WARM_CLAIM_TTL_SECONDS = 30 * 60

#: Hard limits for one run so a large catalogue never turns into an unbounded
#: background job on the web host.
DEFAULT_MAX_PAGES = 5000
DEFAULT_MAX_SECONDS = 15 * 60

_EMPTY_QUERY_HASH = hashlib.sha256(b"").hexdigest()
_EPISODE_PATH = re.compile(r"^/podcast/s[0-9]{2,4}/e[0-9]{2,4}-[-a-zA-Z0-9_]+$")


@dataclass
class WarmResult:
    claimed: bool = False
    candidates: int = 0
    stored: int = 0
    refreshed: int = 0
    already_cached: int = 0
    not_stored: int = 0
    failed: int = 0
    seconds: float = 0.0
    stopped_early: bool = False


def _claim_key(release: str) -> str:
    # Sorts after page keys like the other control keys (see page_cache).
    return f"{page_cache._CACHE_KEY_PREFIX}:zzz-warm:{release}"


def claim_release(release: str) -> bool:
    """Whether this process won the one warm run for ``release``."""

    try:
        return bool(
            page_cache._backend().add(_claim_key(release), time.time(), WARM_CLAIM_TTL_SECONDS)
        )
    except Exception:  # A backend outage: nothing could be stored anyway.
        return False


def previous_release_paths(current_release: str) -> list[str]:
    """Query-free paths the previous releases stored, newest release first.

    Only the shared Redis backend can list its keys; any other backend (the
    database cache used locally and in tests) contributes nothing here.
    """

    backend = page_cache._backend()
    get_client = getattr(getattr(backend, "_cache", None), "get_client", None)
    if get_client is None:
        return []
    marker = f"{page_cache._CACHE_KEY_PREFIX}:v{page_cache.PAGE_CACHE_KEY_VERSION}:"
    try:
        client = get_client(write=False)
        pattern = f"{backend.make_key(marker)}*"
        paths: list[str] = []
        seen: set[str] = set()
        for raw in client.scan_iter(match=pattern, count=1000):
            key = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
            rest = key.split(marker, 1)[-1]
            release, _, remainder = rest.partition(":")
            view_path, _, tail = remainder.partition(":")
            path, _, query_hash = tail.rpartition(":")
            if (
                release == current_release
                or query_hash != _EMPTY_QUERY_HASH
                or view_path not in page_cache.CACHEABLE_VIEWS
                or not path.startswith("/")
                or path in seen
            ):
                continue
            seen.add(path)
            paths.append(path)
        return paths
    except Exception:
        logger.warning("anonymous_page_cache_warm_scan_failed", exc_info=True)
        return []


def lesson_paths() -> list[str]:
    from django.urls import reverse

    from courses.models import SharedLesson

    rows = (
        SharedLesson.objects.filter(
            published=True,
            retired_at__isnull=True,
            module__published=True,
            module__retired_at__isnull=True,
            module__curriculum__course__visible=True,
        )
        .order_by("module__curriculum__course__slug", "module__position", "position", "id")
        .values_list("module__curriculum__course__slug", "module__slug", "slug")
    )
    return [
        reverse(
            "shared_lesson",
            kwargs={"course_slug": course, "module_slug": module, "lesson_slug": lesson},
        )
        for course, module, lesson in rows
    ]


def episode_paths() -> list[str]:
    from content import podcast_content

    paths: list[str] = []
    for record in podcast_content.ordered_podcasts():
        path = str(record.get("public_path") or "").rstrip("/")
        if not _EPISODE_PATH.match(path):
            continue
        paths.append(path)
        if record.get("has_transcript"):
            paths.append(f"{path}/transcript")
    return paths


_SITEMAP_LOC = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>")


def sitemap_paths(client: Any = None) -> list[str]:
    """Every query-free path the public sitemaps list, in sitemap order.

    Read through the same anonymous client the warm renders with, so the list
    is exactly what a crawler is handed: the index, then each child sitemap.
    """

    from urllib.parse import urlsplit

    if client is None:
        from django.test import Client

        client = Client(HTTP_HOST=_canonical_host(), raise_request_exception=False)

    def locations(path: str) -> list[str]:
        response = client.get(path, secure=True)
        if response.status_code != 200:
            return []
        return _SITEMAP_LOC.findall(response.content.decode("utf-8", "replace"))

    paths: list[str] = []
    for child in locations("/sitemap.xml"):
        child_path = urlsplit(child).path
        if not child_path.endswith(".xml"):
            continue
        for location in locations(child_path):
            parts = urlsplit(location)
            if parts.path.startswith("/") and not parts.query and _cacheable_path(parts.path):
                paths.append(parts.path)
    return paths


def _cacheable_path(path: str) -> bool:
    """Whether the page cache stores this path's view at all (else rendering is wasted)."""

    from django.urls import Resolver404, resolve

    try:
        match = resolve(path)
    except Resolver404:
        return False
    func = match.func
    view_class = getattr(func, "view_class", None)
    if view_class is not None:
        view_path = f"{view_class.__module__}.{view_class.__name__}"
    else:
        view_path = f"{getattr(func, '__module__', '')}.{getattr(func, '__name__', '')}"
    return view_path in page_cache.CACHEABLE_VIEWS


def warm_candidates(current_release: str) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for source in (
        previous_release_paths,
        lambda _release: lesson_paths(),
        lambda _release: episode_paths(),
        lambda _release: sitemap_paths(),
    ):
        try:
            found = source(current_release)
        except Exception:
            logger.warning("anonymous_page_cache_warm_source_failed", exc_info=True)
            continue
        for path in found:
            if path not in seen:
                seen.add(path)
                ordered.append(path)
    return ordered


def _canonical_host() -> str:
    """The host a visitor's request carries: the canonical origin's host.

    Falls back to the first concrete ``ALLOWED_HOSTS`` entry (``testserver``
    in tests) when the canonical host is not served here.
    """

    from urllib.parse import urlsplit

    from django.http.request import validate_host

    allowed = list(getattr(settings, "ALLOWED_HOSTS", []))
    canonical = urlsplit(str(getattr(settings, "CANONICAL_ORIGIN", "") or "")).hostname or ""
    if canonical and validate_host(canonical, allowed):
        return canonical
    concrete = [host.lstrip(".") for host in allowed if host and "*" not in host]
    return concrete[0] if concrete else "localhost"


def warm_release(
    *,
    max_pages: int = DEFAULT_MAX_PAGES,
    max_seconds: float = DEFAULT_MAX_SECONDS,
    pause_seconds: float = 0.0,
    claim: bool = True,
) -> WarmResult:
    """Render the release's long-tail anonymous pages into the page cache."""

    result = WarmResult()
    if not page_cache._enabled():
        return result
    release = page_cache._release_identity()
    if claim and not claim_release(release):
        return result
    result.claimed = True
    started = time.monotonic()
    paths = warm_candidates(release)[:max_pages]
    result.candidates = len(paths)

    from django.test import Client

    host = _canonical_host()
    client = Client(HTTP_HOST=host, raise_request_exception=False)
    for path in paths:
        if time.monotonic() - started > max_seconds:
            result.stopped_early = True
            break
        client.cookies.clear()
        try:
            response = client.get(path, secure=True)
        except Exception:
            result.failed += 1
            continue
        outcome = _outcome(response)
        if outcome == "hit" and _stored_by_older_release(response, release):
            outcome = "refreshed" if _rerender(client, path, response) == "stored" else "skipped"
        if outcome == "refreshed":
            result.refreshed += 1
        elif outcome == "hit":
            result.already_cached += 1
        elif outcome == "stored":
            result.stored += 1
        else:
            result.not_stored += 1
        if pause_seconds:
            time.sleep(pause_seconds)
    result.seconds = round(time.monotonic() - started, 1)
    logger.info(
        "anonymous_page_cache_warmed release=%s candidates=%d stored=%d refreshed=%d "
        "already_cached=%d not_stored=%d failed=%d seconds=%s stopped_early=%s",
        release[:12],
        result.candidates,
        result.stored,
        result.refreshed,
        result.already_cached,
        result.not_stored,
        result.failed,
        result.seconds,
        result.stopped_early,
    )
    return result


def _stored_by_older_release(response: Any, release: str) -> bool:
    """Whether a hit was a release-stable page rendered by another release."""

    request = getattr(response, "wsgi_request", None)
    key = page_cache.lookup_key(request) if request is not None else None
    if key is None or f":{page_cache.RENDER_SCOPE_PREFIX}" not in key:
        return False
    stored = page_cache.stored_release(key)
    return stored is not None and stored != release


def _rerender(client: Any, path: str, response: Any) -> str:
    """Drop the stored page and render it again with this release's code."""

    request = getattr(response, "wsgi_request", None)
    key = page_cache.lookup_key(request) if request is not None else None
    if key is None:
        return "skipped"
    try:
        page_cache._backend().delete(key)
    except Exception:
        return "skipped"
    client.cookies.clear()
    return _outcome(client.get(path, secure=True))


def _outcome(response: Any) -> str:
    """``hit``, ``stored`` or ``skipped`` for one warm request.

    Read from the request's own page-cache state and the backend, never from
    the response alone: a ``200`` the middleware refused to store (a cookie, a
    private directive) must not count as warmed.
    """

    from core.access_log_context import PAGE_CACHE_ENVIRON_KEY

    request = getattr(response, "wsgi_request", None)
    if request is None:
        return "skipped"
    state = request.META.get(PAGE_CACHE_ENVIRON_KEY)
    if state == "hit":
        return "hit"
    if state != "miss":
        return "skipped"
    key = page_cache.lookup_key(request)
    try:
        stored = key is not None and page_cache._backend().get(key) is not None
    except Exception:
        stored = False
    return "stored" if stored else "skipped"
