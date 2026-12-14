"""Fill the anonymous page cache for a new release before visitors ask for it.

On 8 Dec 2026 production deployed every 5-15 minutes, and the long-tail
anonymous pages -- shared lessons, podcast episodes and their transcripts,
each requested a few times an hour, often by crawlers walking dozens of
distinct paths in a minute -- were almost always the first request of their
release.  This module renders those pages once per release, in a separate
low-priority process started at gunicorn boot (``gunicorn.conf.py``), so the
visitor's request is a page-cache hit instead of a render.  The warm request
is an ordinary anonymous ``GET`` through the full middleware stack: no cookie,
no credential header, no query string.  It therefore stores exactly the entry
the first anonymous visitor's request would have stored -- a credentialed or
per-user response can never be produced here, and a token-bearing URL (such as
``/events/registration/verify``) is never addressed: only canonical public
paths without a query are rendered.

The candidate list includes public paths visited in the last 24 hours, prior
render scopes' cached paths, and the published podcast and lesson catalogues.
Recent traffic leads each group, and podcast and other paths alternate so a
bounded run reaches both. Every request still checks the current fingerprint
and data generation via the normal page-cache lookup.

The whole sitemap is not rendered at boot any more (intake 949f18e6: with ~6
releases an hour it stored ~2,400 pages per release, took 8-10 minutes and two
runs overlapped); the twice-daily edge warm (``deploy/sitemap_warm.py``) walks
it instead.

One release is warmed by one process: replicas booting the same release race
for a short-lived claim in the shared backend and the losers exit.  A newer
release also takes over a global running mark, and an older run still going
checks the mark after every batch of ``WARM_BATCH_SIZE`` pages and stops.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass
from itertools import zip_longest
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
#: A release that changes a template re-keys every page, and re-rendering all
#: ~2,500 stored paths took 190 s on 9 Dec 2026 (intake 949f18e6).  The warm
#: stops at this budget; pages it did not reach render on their first visit.
DEFAULT_MAX_SECONDS = 100

#: Pages rendered between two checks of the global running mark: a newer
#: release's warm stops an older one within one batch.
WARM_BATCH_SIZE = 20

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
    cpu_seconds: float = 0.0
    attempted: int = 0
    podcast_candidates: int = 0
    podcast_ready: int = 0
    stopped_early: bool = False
    superseded: bool = False


def _claim_key(release: str) -> str:
    # Sorts after page keys like the other control keys (see page_cache).
    return f"{page_cache._CACHE_KEY_PREFIX}:zzz-warm:{release}"


#: The one global mark naming the release whose warm should be running now.
RUNNING_KEY = f"{page_cache._CACHE_KEY_PREFIX}:zzz-warm-running"


def claim_release(release: str) -> bool:
    """Whether this process won the one warm run for ``release``.

    The winner also takes the global running mark, so an older release's warm
    still going sees it is superseded (``still_running``) and stops.
    """

    backend = page_cache._backend()
    try:
        if not backend.add(_claim_key(release), time.time(), WARM_CLAIM_TTL_SECONDS):
            return False
    except Exception:  # A backend outage: nothing could be stored anyway.
        return False
    try:
        backend.set(RUNNING_KEY, release, WARM_CLAIM_TTL_SECONDS)
    except Exception:
        logger.warning("anonymous_page_cache_warm_mark_failed", exc_info=True)
    return True


def still_running(release: str) -> bool:
    """Whether ``release`` still holds the running mark (no newer warm took it).

    An unreadable or expired mark keeps the run going: only a newer release's
    explicit mark stops it.
    """

    try:
        holder = page_cache._backend().get(RUNNING_KEY)
    except Exception:
        return True
    return holder is None or holder == release


def release_running_mark(release: str) -> None:
    """Drop the running mark at the end of a run, unless a newer warm holds it."""

    backend = page_cache._backend()
    try:
        if backend.get(RUNNING_KEY) == release:
            backend.delete(RUNNING_KEY)
    except Exception:
        pass


def previous_release_paths(current_scope: str) -> list[str]:
    """Query-free paths stored under another key scope and not under ``current_scope``.

    ``current_scope`` is the key scope this process stores under
    (``page_cache.current_key_scope()``); a path already stored there needs no
    render.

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
        current: set[str] = set()
        for raw in client.scan_iter(match=pattern, count=1000):
            key = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
            rest = key.split(marker, 1)[-1]
            scope, _, remainder = rest.partition(":")
            view_path, _, tail = remainder.partition(":")
            path, _, query_hash = tail.rpartition(":")
            if (
                query_hash != _EMPTY_QUERY_HASH
                or view_path not in page_cache.CACHEABLE_VIEWS
                or not path.startswith("/")
            ):
                continue
            if scope == current_scope:
                current.add(path)
                continue
            if path in seen:
                continue
            seen.add(path)
            paths.append(path)
        return [path for path in paths if path not in current]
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


def warm_candidates(current_scope: str) -> list[str]:
    """Start with the homepage, then interleave podcast and other paths.

    The full sitemap (``sitemap_paths``) is deliberately not here (intake
    949f18e6); the twice-daily edge warm walks it.
    """

    from core.cache_backends import FailOpenRedisCache

    backend = page_cache._backend()
    recent = (
        [
            path
            for path in backend.recent_paths(
                page_cache.RECENT_PATHS_KEY, time.time() - page_cache.RECENT_PATHS_SECONDS
            )
            if _cacheable_path(path)
        ]
        if isinstance(backend, FailOpenRedisCache)
        else []
    )
    podcast: list[str] = []
    other: list[str] = []
    seen = {"/"}
    for source in (
        lambda: recent,
        lambda: previous_release_paths(current_scope),
        episode_paths,
        lesson_paths,
    ):
        try:
            found = source()
        except Exception:
            logger.warning("anonymous_page_cache_warm_source_failed", exc_info=True)
            continue
        for path in found:
            if path in seen or not path.startswith("/") or path.startswith("//"):
                continue
            seen.add(path)
            (podcast if _is_podcast(path) else other).append(path)
    return [
        "/",
        *(path for pair in zip_longest(podcast, other) for path in pair if path is not None),
    ]


def _is_podcast(path: str) -> bool:
    return path == "/podcast" or path.startswith("/podcast/")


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
    batch_size: int = WARM_BATCH_SIZE,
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
    cpu_started = time.process_time()
    scope = page_cache.current_key_scope()
    paths = warm_candidates(scope)
    result.candidates = len(paths)
    result.podcast_candidates = sum(_is_podcast(path) for path in paths)

    from django.test import Client
    from django.utils.encoding import escape_uri_path

    host = _canonical_host()
    client = Client(HTTP_HOST=host, raise_request_exception=False)
    for index, path in enumerate(paths[:max_pages]):
        if time.monotonic() - started > max_seconds:
            result.stopped_early = True
            break
        if claim and index and index % max(batch_size, 1) == 0 and not still_running(release):
            result.stopped_early = True
            result.superseded = True
            break
        client.cookies.clear()
        result.attempted += 1
        try:
            response = client.get(escape_uri_path(path), secure=True)
        except Exception:
            result.failed += 1
            continue
        outcome = _outcome(response)
        if _is_podcast(path) and outcome in {"hit", "stored"}:
            result.podcast_ready += 1
        if outcome == "hit":
            result.already_cached += 1
        elif outcome == "stored":
            result.stored += 1
        else:
            result.not_stored += 1
        if pause_seconds:
            time.sleep(pause_seconds)
    result.stopped_early |= result.attempted < result.candidates
    if claim:
        release_running_mark(release)
    result.seconds = round(time.monotonic() - started, 1)
    result.cpu_seconds = round(time.process_time() - cpu_started, 1)
    logger.info(
        "anonymous_page_cache_warmed release=%s scope=%s candidates=%d stored=%d refreshed=%d "
        "already_cached=%d not_stored=%d failed=%d attempted=%d "
        "podcast_candidates=%d podcast_ready=%d seconds=%s cpu_seconds=%s "
        "stopped_early=%s superseded=%s",
        release[:12],
        scope,
        result.candidates,
        result.stored,
        result.refreshed,
        result.already_cached,
        result.not_stored,
        result.failed,
        result.attempted,
        result.podcast_candidates,
        result.podcast_ready,
        result.seconds,
        result.cpu_seconds,
        result.stopped_early,
        result.superseded,
    )
    return result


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
    stored_at = getattr(response, page_cache.STORED_AT_ATTR, None)
    if state != "miss" or stored_at is None:
        return "skipped"
    key = page_cache.lookup_key(request)
    try:
        entry = page_cache._backend().get(key) if key is not None else None
    except Exception:
        return "skipped"
    return (
        "stored" if isinstance(entry, dict) and entry.get("stored_at") == stored_at else "skipped"
    )
