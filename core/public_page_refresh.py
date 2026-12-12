"""Keep the hottest anonymous pages and their shared public halves fresh.

``core.page_cache_warm`` fills the page cache once per release.  That does not
help a page that goes stale *between* deploys, and ``/courses/<slug>`` does so
all the time: its anonymous page re-renders once a registration count moved
and the page is ``COUNT_FRESHNESS_SECONDS`` (300 s) old -- with ~40
registrations an hour that is every page older than five minutes -- and its
shared public half (``course-family-page`` in ``core.shared_public_cache``,
also read by every signed-in request) expires after the same 300 s.  On
8 Dec 2026 (15:42-16:44 UTC) 38 of 57 anonymous requests to the route were
page-cache misses, half of them full cold builds (12-15 statements,
150-830 ms CPU), and signed-in requests paid the same cold build whenever
they were the first after the expiry (intake 8b1768de).

This module is the background half: a long-running, low-priority process
started at gunicorn boot (``manage.py refresh_public_pages``) renews, every
``REFRESH_AGE_SECONDS``:

1. every visible family's shared public half, built by the request path's own
   builder with no reader (``refresh_course_family_public_entries``), and the
   /courses catalogue's (``refresh_course_list_public_entry``), and
2. every family's anonymous page and /courses, through an ordinary anonymous ``GET`` of
   the full middleware stack, exactly as ``core.page_cache_warm`` does: the
   stored entry is dropped first so the request renders and stores a new one.

A refresh also runs at once when the page-cache generation moved (a content
write orphaned every page) or the day changed (the family entry is bucketed
by day), and on the first tick of a release.  Visitors therefore find a
stored page no older than about two minutes, which is also inside the count
freshness the anonymous page promised before.

Replicas run one refresher each; a short claim in the shared backend makes
one of them do each refresh, and the shared state records what was refreshed
for which generation.  The claim is one for the whole site, not one per
release: during a rolling release the draining container of the previous
release and the new one never render the same pages side by side.  The first
refresh of a release also takes the release over (``_owner_key``); from then
on a refresher of any other release yields, so a release is refreshed by one
container at a time, not by every container that boots or drains
(intake 0f5c8c4d).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from django.utils import timezone

from core import page_cache

logger = logging.getLogger(__name__)

#: Renew a page and its shared half once they are this old.  Well inside the
#: 300 s TTL / count-freshness window, so a visitor never meets an expiry.
REFRESH_AGE_SECONDS = 120

#: How often a refresher looks at the shared state.  Bounds how long pages
#: stay orphaned after a content write.
TICK_SECONDS = 15

#: One refresh claim; long enough for a slow run, short enough that a crashed
#: refresher does not stop the others for long.
CLAIM_TTL_SECONDS = 90

_STATE_TTL_SECONDS = 24 * 3600


@dataclass
class RefreshResult:
    refreshed: bool = False
    reason: str = ""
    entries: int = 0
    pages_stored: int = 0
    pages_failed: int = 0
    event_values: int = 0
    seconds: float = 0.0


def _state_key(release: str) -> str:
    # Sorts after page keys like the other control keys (see page_cache).
    return f"{page_cache._CACHE_KEY_PREFIX}:zzz-refresh:{release}"


def _claim_key() -> str:
    """One refresh at a time for the whole site, whichever release runs it."""
    return f"{page_cache._CACHE_KEY_PREFIX}:zzz-refresh-claim"


def _owner_key() -> str:
    """The release whose refresher runs the age refreshes now (the newest booted)."""
    return f"{page_cache._CACHE_KEY_PREFIX}:zzz-refresh-owner"


def refresh_due(state: Any, *, generation: str, day: str, now: float) -> str:
    """Why a refresh is due now (``""`` when it is not)."""

    if not isinstance(state, dict):
        return "first"
    if state.get("generation") != generation:
        return "generation"
    if state.get("day") != day:
        return "day"
    at = state.get("at")
    if not isinstance(at, (int, float)) or now - at >= REFRESH_AGE_SECONDS:
        return "age"
    return ""


def _render_anonymous_page(client: Any, path: str) -> bool:
    """Drop the stored anonymous page for ``path`` and render a fresh one into the cache."""

    from core.page_cache_warm import _outcome

    response = client.get(path, secure=True)
    if _outcome(response) == "stored":
        return True
    request = getattr(response, "wsgi_request", None)
    key = page_cache.lookup_key(request) if request is not None else None
    if key is None:
        return False
    page_cache._backend().delete(key)
    client.cookies.clear()
    return _outcome(client.get(path, secure=True)) == "stored"


def _refresh_course_list_entry() -> list[str]:
    """The /courses catalogue's shared half and page path (intake 633ca85c)."""

    from core.request_cache import bind_request_memo, reset_request_memo
    from courses.views.course_list import refresh_course_list_public_entry

    token = bind_request_memo()
    try:
        return [refresh_course_list_public_entry()]
    except Exception:
        logger.warning("course_list_refresh_failed", exc_info=True)
        return []
    finally:
        reset_request_memo(token)


def _prebuild_ended_event_values() -> int:
    """Ended events' page values, built before a crawler's miss needs them (intake fa3ac061)."""

    from content.event_page_values import prebuild_ended_event_values
    from core.db_router import replica_reads

    try:
        with replica_reads():
            return prebuild_ended_event_values()
    except Exception:
        logger.warning("ended_event_values_prebuild_failed", exc_info=True)
        return 0


def refresh_once(*, force: bool = False) -> RefreshResult:
    """One tick: refresh the family entries and pages if due and claimed."""

    from django.test import Client

    from core.db_router import replica_reads
    from core.page_cache_warm import _canonical_host
    from courses.views.course_page_context import refresh_course_family_public_entries

    result = RefreshResult()
    if not page_cache._enabled():
        return result
    backend = page_cache._backend()
    release = page_cache._release_identity()
    # The family landings also read the opt-in project-gallery family; its
    # token turns over at most once a minute, so an import refreshes them
    # here instead of in a visitor's request (intake 5dc7f3e2).
    generation = page_cache.cache_generation(page_cache.ALL_FAMILIES)
    if generation is None:
        return result
    day = timezone.localdate(timezone.now()).isoformat()
    now = time.time()
    try:
        state = backend.get(_state_key(release))
    except Exception:
        return result
    reason = "forced" if force else refresh_due(state, generation=generation, day=day, now=now)
    if not reason:
        return result
    try:
        # A release's first refresh takes the site over; any other refresh
        # yields to a newer release that has done so (an old container
        # still draining during a rollout).
        if reason not in ("first", "forced") and backend.get(_owner_key()) not in (None, release):
            return result
        if not backend.add(_claim_key(), now, CLAIM_TTL_SECONDS):
            return result
    except Exception:
        return result
    started = time.monotonic()
    result.refreshed = True
    result.reason = reason
    try:
        if reason in ("first", "forced"):
            backend.set(_owner_key(), release, _STATE_TTL_SECONDS)
        # Public rows only, read like an anonymous GET would read them.
        with replica_reads():
            paths = refresh_course_family_public_entries()
            paths.extend(_refresh_course_list_entry())
        result.entries = len(paths)
        client = Client(HTTP_HOST=_canonical_host(), raise_request_exception=False)
        for path in paths:
            client.cookies.clear()
            try:
                if _render_anonymous_page(client, path):
                    result.pages_stored += 1
                else:
                    result.pages_failed += 1
            except Exception:
                result.pages_failed += 1
        result.event_values = _prebuild_ended_event_values()
        backend.set(
            _state_key(release),
            {"generation": generation, "day": day, "at": now},
            _STATE_TTL_SECONDS,
        )
    except Exception:
        logger.warning("public_page_refresh_failed", exc_info=True)
    finally:
        try:
            backend.delete(_claim_key())
        except Exception:
            pass
    result.seconds = round(time.monotonic() - started, 2)
    logger.info(
        "public_page_refresh reason=%s entries=%d pages_stored=%d pages_failed=%d "
        "event_values=%d seconds=%s",
        result.reason,
        result.entries,
        result.pages_stored,
        result.pages_failed,
        result.event_values,
        result.seconds,
    )
    return result


def run_forever(*, tick_seconds: float = TICK_SECONDS) -> None:
    """The refresher loop; never raises."""

    from django.db import close_old_connections

    while True:
        # Like a request: drop a connection the database closed meanwhile.
        close_old_connections()
        try:
            refresh_once()
        except Exception:
            logger.warning("public_page_refresh_tick_failed", exc_info=True)
        time.sleep(tick_seconds)
