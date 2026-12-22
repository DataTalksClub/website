"""Batch public content stamps and site chrome from the default cache."""

from __future__ import annotations

from collections.abc import Hashable
from typing import Any

from core.ttl_cache import SharedTTLCache

SharedRead = tuple[SharedTTLCache[Any, Any], Hashable]


def _stamp_entries(path: str, *, editorial_only: bool, event_detail: bool) -> list[SharedRead]:
    from content import catalogue

    entries: list[SharedRead] = [(catalogue._SYNCED_STAMPS_CACHE._shared, "all")]
    if editorial_only or path.startswith("/books/"):
        return entries
    if path == "/docs" or path.startswith("/docs/"):
        from content.docs_reader import docs_stamp_shared_read

        entries.append(docs_stamp_shared_read())
        return entries

    from events import queries as event_queries

    if path.startswith("/people/"):
        entries.extend(
            (
                (catalogue._EVENT_CREDIT_STAMP_CACHE._shared, "event_credit"),
                (event_queries._PUBLISHED_RECORDS_STAMP_CACHE._shared, "published"),
            )
        )
        return entries

    if path.startswith("/wiki/"):
        from content import wiki_reader

        entries.extend(
            (
                (event_queries._PUBLISHED_RECORDS_STAMP_CACHE._shared, "published"),
                (wiki_reader._WIKI_STAMP_CACHE._shared, "wiki"),
            )
        )
        return entries

    entries.extend(
        (
            (catalogue._EVENT_CREDIT_STAMP_CACHE._shared, "event_credit"),
            (event_queries._PUBLISHED_RECORDS_STAMP_CACHE._shared, "published"),
        )
    )
    if path == "/events/past" or path.startswith("/events/series/"):
        from content import podcast_hub

        entries.append((podcast_hub._EVENT_INDEX_STAMP_CACHE._shared, "published"))
    if not event_detail:
        from content import wiki_reader

        entries.append((wiki_reader._WIKI_STAMP_CACHE._shared, "wiki"))
    return entries


def warm_prefetched_docs_chrome() -> None:
    from django.db import DatabaseError

    from core.configuration import InvalidOperationalSetting
    from core.navigation import navigation_shared_read, public_primary_navigation
    from core.request_cache import READ_PATH_MEMO_KEY, current_memo
    from core.site_settings import announcement_shared_read, public_announcement

    memo = current_memo()
    if not memo or not memo.get("core.ttl_cache:prefetched"):
        return
    path = str(memo.get(READ_PATH_MEMO_KEY, ""))
    if path != "/docs" and not path.startswith("/docs/"):
        return

    # Docs render through review_views, so they bypass the chrome warm-up in
    # public_views. Consume the batch before site_context decides to fetch it.
    if announcement_shared_read() is not None:
        try:
            public_announcement()
        except (DatabaseError, InvalidOperationalSetting):
            pass  # The site context processor handles and reports this.
    if navigation_shared_read() is not None:
        public_primary_navigation()


def prefetch_public_stamps(*, editorial_only: bool = False, event_detail: bool = False) -> None:
    """Batch the shared reads needed before a public page renders."""

    from core.navigation import navigation_shared_read
    from core.request_cache import READ_PATH_MEMO_KEY, current_memo
    from core.site_settings import announcement_shared_read
    from core.ttl_cache import prefetch_shared_entries

    memo = current_memo()
    if memo is None or memo.get(("content.public_prefetch", "stamps")):
        return
    memo[("content.public_prefetch", "stamps")] = True
    path = str(memo.get(READ_PATH_MEMO_KEY, ""))
    entries = _stamp_entries(path, editorial_only=editorial_only, event_detail=event_detail)
    announcement = announcement_shared_read()
    navigation = navigation_shared_read()
    entries.extend(entry for entry in (announcement, navigation) if entry is not None)
    prefetch_shared_entries(entries)
