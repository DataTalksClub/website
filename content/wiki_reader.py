"""The wiki page read model, over the shared knowledge base app.

Wiki pages are ``community_base.knowledge_base.KnowledgeBasePage`` rows in the
``wiki`` section, written by the ``dtc-podwiki`` parser (D7.1). The package app
owns the row, the title, the summary and the stored ``public_path``, which is
the ``/wiki/<slug>`` path the page has always served at; everything else a wiki
page is -- its parsed blocks, its tags, its relations and its heading fragment
ids -- is the site's own record, which the package stores and never interprets.

The graph, the search corpus and the declared asset paths are not pages. They
stay ``content.catalogue`` singletons, and the knowledge graph composition over
them stays in ``content.wiki_content``.

A database with no synced wiki publishes nothing: the hub renders empty and
every wiki detail route 404s. A database failure raises rather than resolving to
an empty catalogue that a retry would then serve from cache (ARC-01).
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from community_base.content_sync.models import ContentSource as EngineContentSource
from community_base.knowledge_base import hierarchy
from community_base.knowledge_base.models import SECTION_WIKI, KnowledgeBasePage
from django.db.models import Count, Max

from core.ttl_cache import TieredTTLCache

#: The sync source whose pages publish the wiki. A disabled source publishes
#: nothing, the way a disabled source empties every other synced collection.
WIKI_SOURCE_SLUG = "dtc-podwiki"

#: One published wiki page, exactly as the parser stored it. The pages read
#: these as mappings because that is what a wiki record is: blocks, tags and
#: relations rather than a shape worth naming a dataclass over.
Record = dict[str, Any]


#: The rows a derived wiki entry (pre-rendered page fragments, the credited
#: people index) is read from: synced documents and their sources, the wiki
#: pages and people, and the event rows an event card or a speaker credit
#: draws.  A write to one of these replaces the shared generation of those
#: caches at once; the stamps in their keys stay the authority.
#:
#: Deliberately *not* listed: the write-heavy rows a wiki page never reads --
#: registrations and their bookkeeping, reminders, feedback, integration
#: attempts, sync/webhook logs, social card images.  As whole apps they
#: replaced every wiki page's fragments on each signup, reminder run or
#: webhook, so the next readers of every page paid a full cold rebuild
#: (~260-300 ms, 13-14 statements on the prod copy) for an unchanged page.
WIKI_DERIVED_SOURCE_LABELS = frozenset(
    {
        # Synced documents (the editorial catalogue, people, the wiki graph).
        "cb_content_sync.contentsource",
        "content.activecontentpath",
        "content.contentasset",
        "content.contentdocument",
        "content.contentrelation",
        "content.contentrelease",
        "content.contentsource",
        "content.eventmergedidentity",
        "content.eventsource",
        "content.podcastepisodepicture",
        "content.resourcepagesettings",
        "content.synceddocument",
        # The wiki pages themselves and the people they link.
        "cb_knowledge_base.knowledgebasepage",
        "cb_knowledge_base.person",
        # What an event card or a speaker credit draws.
        "events.event",
        "events.eventhost",
        "events.eventseries",
        "events.host",
        "event_registrants.cohortsignupevents",
        "event_registrants.defaulteventhost",
        "event_registrants.eventcohort",
        "event_registrants.eventoperatorconfig",
        "event_registrants.eventsponsor",
    }
)


def wiki_event_stamp() -> tuple[Any, ...]:
    """The published-events stamp without its registration-count tables.

    A wiki page reads events for their speakers (person links) and, in its
    reading list, as timeline cards; ``wiki_detail`` is a count-free view to
    the anonymous page cache (``core.page_cache.COUNT_FREE_VIEWS``), so a
    registration must not rebuild every wiki page.  A card's count refreshes
    with the fragment entry's shared TTL instead.  Any other event, host,
    sponsor, cohort, series or provenance write still moves this stamp.
    """

    try:
        from events.queries import _REGISTRATION_STAMP_POSITIONS, _published_records_stamp

        stamp = _published_records_stamp()
    except Exception:
        return ((0, ""),)
    return tuple(
        part for index, part in enumerate(stamp) if index not in _REGISTRATION_STAMP_POSITIONS
    )


# Shared across workers (intake 3d5da444): on its own five-second clock each
# worker re-ran the aggregate on most /wiki/search requests.  Only the page and
# source rows the aggregate reads replace it: a sync or webhook log row does not.
_WIKI_STAMP_CACHE: TieredTTLCache[str, tuple[int, str]] = TieredTTLCache(
    "wiki-sync-stamp",
    shared_ttl_seconds=600.0,
    invalidated_by_labels=frozenset({"cb_content_sync.contentsource"}),
    invalidated_by_apps=frozenset({"cb_knowledge_base"}),
)


def wiki_sync_stamp() -> tuple[int, str]:
    """A cheap stamp that moves whenever the published wiki pages could have.

    The same contract as ``content.catalogue.synced_stamp``: it changes exactly
    when a sync writes the wiki pages, so a cached read follows a sync instead
    of outliving it. A database failure raises, so an outage can never enter the
    cache below disguised as an empty catalogue.

    Within one request the aggregate runs once, memoized through the
    per-request memo (``core.request_cache``), and across requests and workers
    the stamp lives in the shared cache (``TieredTTLCache``) with write
    invalidation.
    """

    from core.request_cache import memoized

    def read() -> tuple[int, str]:
        stamp = _published_pages().aggregate(total=Count("id"), latest=Max("updated_at"))
        return (int(stamp["total"] or 0), str(stamp["latest"] or ""))

    return memoized(
        "content.wiki_reader.wiki_sync_stamp",
        lambda: _WIKI_STAMP_CACHE.get_or_compute("wiki", read),
    )


def _published_pages():
    """The published wiki pages of the enabled source.

    Ownership is the page's ``source`` foreign key. C7.9c (community-base
    v0.5.0) gave ``source_content_id`` back its documented meaning -- the
    item's own ``content_id`` from the content format -- and moved the source
    it used to hold into the key that names it.
    """

    source_ids = EngineContentSource.objects.filter(
        slug=WIKI_SOURCE_SLUG, is_enabled=True
    ).values_list("id", flat=True)
    return hierarchy.published_pages(SECTION_WIKI).filter(source_id__in=source_ids)


def _record(page: KnowledgeBasePage) -> Record:
    """One page as the hub, the detail page and the feeds read it.

    The stored columns win over the record they are also written into: the
    public path a reader follows is the page's own ``public_path``, not a copy
    of it inside the site's metadata.
    """

    record = dict(page.record) if isinstance(page.record, dict) else {}
    record.update(
        {
            "slug": page.slug,
            "public_path": page.get_absolute_url(),
            "title": page.title,
            "summary": page.summary,
            "source_path": page.source_path or "",
        }
    )
    return record


@lru_cache(maxsize=2)
def _wiki_state(stamp: tuple[int, str]) -> tuple[Record, ...]:
    """The published wiki pages of exactly one synced state, A-Z.

    The query is bound to the stamp the cache key names, so a warmed answer
    cannot outlive the rows it was read from. A zero count is an absent source
    or an empty one -- an empty wiki, not a failure -- so it answers without
    reading rows.

    The row table carries no order column: the A-Z order the hub pages through
    is a catalogue fact, so the reader derives it from the records themselves.
    """

    if not stamp[0]:
        return ()
    pages = [_record(page) for page in _published_pages()]
    pages.sort(key=lambda record: (str(record["title"]).casefold(), str(record["slug"])))
    return tuple(pages)


_last_by_slug: tuple[tuple[int, str], dict[str, Record]] | None = None


@lru_cache(maxsize=2)
def _wiki_by_slug(stamp: tuple[int, str]) -> dict[str, Record]:
    global _last_by_slug
    built = {str(record["slug"]): record for record in _wiki_state(stamp) if record.get("slug")}
    _last_by_slug = (stamp, built)
    return built


@lru_cache(maxsize=2)
def _wiki_by_path(stamp: tuple[int, str]) -> dict[str, Record]:
    return {
        str(record["public_path"]): record
        for record in _wiki_state(stamp)
        if record.get("public_path")
    }


@lru_cache(maxsize=128)
def _wiki_page_by_slug(stamp: tuple[int, str], slug: str) -> Record | None:
    """Load one published wiki page by ``(section, slug)`` unique index on demand.

    A cold worker answering ``GET /wiki/<slug>`` (or a 404 probe) reads only the
    addressed row (~10 kB) instead of detoasting and deserializing every wiki
    page's JSONB ``record`` (~3 MB across 283 rows).  Wiki pages are a flat set
    (``parent_id IS NULL`` enforced by ``KnowledgeBasePage.clean``), so
    ``cb_kb_page_root_slug_unique`` resolves the row in one unique index probe.
    """

    if not stamp[0] or not slug:
        return None
    row = _published_pages().filter(parent_id__isnull=True, slug=slug).order_by().first()
    return _record(row) if row is not None else None


@lru_cache(maxsize=2)
def _wiki_card_meta_by_slug(stamp: tuple[int, str]) -> dict[str, tuple[str, str, str]]:
    """``{slug: (title, summary, public_path)}`` without loading JSONB ``record``."""

    if not stamp[0]:
        return {}
    held = _last_by_slug
    if (
        held is not None
        and held[0] == stamp
        and _wiki_by_slug.cache_info().currsize > 0
        and _wiki_state.cache_info().currsize > 0
    ):
        return {
            slug: (
                str(record["title"]),
                str(record.get("summary", "")),
                str(record["public_path"]),
            )
            for slug, record in held[1].items()
        }
    rows = _published_pages().order_by().values_list("slug", "title", "summary", "public_path")
    return {
        str(slug): (
            str(title),
            str(summary or ""),
            str(public_path) if public_path else f"/{SECTION_WIKI}/{slug}/",
        )
        for slug, title, summary, public_path in rows
        if slug
    }


def wiki_pages() -> tuple[Record, ...]:
    """The wiki catalogue, in the A-Z order the hub pages through."""

    return _wiki_state(wiki_sync_stamp())


def wiki_pages_by_slug() -> dict[str, Record]:
    """The wiki catalogue indexed by slug for O(1) lookup."""

    return _wiki_by_slug(wiki_sync_stamp())


_DEFAULT_WIKI_PAGES_BY_SLUG = wiki_pages_by_slug


def wiki_pages_by_path() -> dict[str, Record]:
    """The wiki catalogue indexed by canonical public path for O(1) lookup."""

    return _wiki_by_path(wiki_sync_stamp())


def wiki_card_meta_by_slug() -> dict[str, tuple[str, str, str]]:
    """Lightweight ``{slug: (title, summary, public_path)}`` for related-card lookups."""

    return _wiki_card_meta_by_slug(wiki_sync_stamp())


def wiki_page(slug: str) -> Record | None:
    """One wiki page, or ``None`` when the wiki does not publish it."""

    if not slug:
        return None
    if wiki_pages_by_slug is not _DEFAULT_WIKI_PAGES_BY_SLUG:
        return wiki_pages_by_slug().get(slug)
    stamp = wiki_sync_stamp()
    if not stamp[0]:
        return None
    held = _last_by_slug
    if (
        held is not None
        and held[0] == stamp
        and _wiki_by_slug.cache_info().currsize > 0
        and _wiki_state.cache_info().currsize > 0
    ):
        return held[1].get(slug)
    return _wiki_page_by_slug(stamp, slug)


__all__ = [
    "Record",
    "wiki_card_meta_by_slug",
    "wiki_page",
    "wiki_pages",
    "wiki_pages_by_path",
    "wiki_pages_by_slug",
    "wiki_sync_stamp",
]
