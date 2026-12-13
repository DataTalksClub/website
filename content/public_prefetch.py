"""Batched cache reads for public content & event pages.

Prod (live ``28170dd``) showed ``GET /people/<slug>.html`` at ``p95=2924 ms``
with ``cache_n=9.3`` Redis round trips and ``GET /events/<id>/<slug>`` at
``p95=1342 ms``.  Each stamp aggregate (catalogue, event-credit, wiki,
event-published) is its own ``TieredTTLCache`` with its own shared entry, so a
cold render paid one ``get_many`` per stamp plus one for the site chrome
(announcement + navigation).  The helpers just shipped to ``main``
(``prefetch_shared_public_many``, ``SharedTTLCache.get_many_or_compute``,
``add_many_nx``, batched ``store_response``) collapse sequential shared-cache
``GET``/``get_many`` calls into one round trip per backend.

This module is the content-side batching point (``core/`` is out of scope for
this workstream).  Views call :func:`prefetch_public_stamps` at the top, before
any catalogue / event / wiki read, so the subsequent ``TieredTTLCache``
lookups hit the request-memo prefetched entries.  The page's own
shared-public values need no explicit batch here: ``prefetch=True`` values
ride the page manifest's own batching (``core.shared_public_cache``), which
consults the explicit batch memo solely for ``prefetch=False`` values -- and
the one such value in scope (the minute-bucketed upcoming Q&A link) is a
single key per request.  Multi-key ``SharedTTLCache`` batching lives where the
keys actually fan out together: ``content.wiki_person_links`` fetches its
structured + fallback indexes with ``get_many_or_compute``.
"""

from __future__ import annotations

from typing import Any


def prefetch_public_stamps() -> None:
    """Prefetch every stamp aggregate public pages fan out to, in one round trip.

    Covers the catalogue stamps (``content.catalogue``), the wiki stamp
    (``content.wiki_reader``), the event-published stamp (``events.queries``)
    and the site chrome (announcement + navigation) so the render that follows
    pays one ``get_many`` on ``CACHES["default"]`` instead of one per cache.
    Outside a request this does nothing.  Idempotent per request.
    """

    try:
        from core.request_cache import current_memo
    except Exception:
        current_memo = None  # type: ignore[assignment]
    try:
        memo = current_memo() if current_memo is not None else None
    except Exception:
        memo = None
    if memo is not None:
        if memo.get(("content.public_prefetch", "stamps")):
            return
        memo[("content.public_prefetch", "stamps")] = True
    try:
        from core.ttl_cache import prefetch_shared_entries
    except Exception:
        return
    entries: list[tuple[Any, Any]] = []
    try:
        from content import catalogue, wiki_reader

        entries.append((catalogue._SYNCED_STAMPS_CACHE._shared, "all"))
        entries.append((catalogue._EVENT_CREDIT_STAMP_CACHE._shared, "event_credit"))
        entries.append((wiki_reader._WIKI_STAMP_CACHE._shared, "wiki"))
    except Exception:
        pass
    try:
        from events.queries import _PUBLISHED_RECORDS_STAMP_CACHE

        entries.append((_PUBLISHED_RECORDS_STAMP_CACHE._shared, "published"))
    except Exception:
        pass
    # Site chrome every render reads (``core.context_processors.site_context``):
    # prefetch it here so the template render adds no round trip of its own.
    try:
        from core.navigation import navigation_shared_read
        from core.site_settings import announcement_shared_read

        for entry in (announcement_shared_read(), navigation_shared_read()):
            if entry is not None:
                entries.append(entry)
    except Exception:
        pass
    if not entries:
        return
    try:
        prefetch_shared_entries(entries)
    except Exception:
        pass
