"""Read the published editorial catalogue from the database.

The public pages -- the blog, the podcast, the book archive, the profiles, the
wiki's graph -- read their records from database rows, and this module is the
one place that turns those rows into the records the views and templates read,
with a function per kind rather than one dictionary holding every kind at once.
The wiki *pages* left for the shared knowledge base app in D7.1; what stays here
is the graph, the search index and the declared asset paths that go with them,
and :mod:`content.wiki_reader` reads the pages.

They share a module because they share everything that makes the read work:
the same publishing authority per kind, the same stored editorial order, and
the same cache key. Split per kind, that resolution would be written seven
times and could drift seven ways.

During the #384 cutover the wiki kinds, the editorial collections, the
people profiles, the media records and the course catalogue copies have a
second authority ahead of the staged pipeline's retirement: the
community_base sync engine's :class:`~content.models.SyncedDocument` rows,
written by the ``dtc-podwiki``, ``dtc-content``, ``dtc-main-site`` and
course-repository parsers. The staged ``dtc-public-content`` release still
publishes the remaining kinds -- the manifest and its derived records --
until the pipeline is retired. Each kind reads exactly one authority --
never a blend and never a fallback.

A database with no published rows publishes nothing. That is a normal state,
not a failure: hubs render empty and detail lookups miss, which is what an
un-ingested database should do.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from functools import lru_cache
from typing import Any
from uuid import UUID

from django.conf import settings
from django.db.models import Count, Max, Q

from core.ttl_cache import SharedTTLCache, TieredTTLCache

from . import wiki_reader
from .catalogue_metadata import METADATA_SPLIT_KINDS
from .models import ContentDocument, ContentSource, SyncedDocument
from .podcast_routes import podcast_canonical_path
from .public_graph import validate_wiki_graph
from .public_text import strip_leaked_target_attributes
from .sync_parsers.course import COURSE_SOURCE_SLUGS
from .sync_parsers.other_projects import OTHER_PROJECTS_KIND

logger = logging.getLogger(__name__)

#: One published record, exactly as the import stored it. The pages read these
#: as mappings because that is what the catalogue's own records are: a book has
#: authors and a cover, a wiki page has relations, and no two kinds share a
#: shape worth naming a dataclass over.
Record = dict[str, Any]

#: The registered source whose active release publishes the editorial
#: catalogue: articles, podcasts, books, people, wiki pages and the derived
#: graph, search and route records that go with them.
PUBLIC_CONTENT_STABLE_ID = "dtc-public-content"

#: The collections the catalogue publishes.
COLLECTION_NAMES = (
    "articles",
    "podcasts",
    "books",
    "people",
    "wiki",
    "courses",
    "media",
)
#: The document kind each collection's records are stored under. The import
#: names a kind by dropping the collection's plural ``s``, which leaves
#: "people", "wiki" and "media" spelled as they are.
COLLECTION_KINDS = {name: name.rstrip("s") or name for name in COLLECTION_NAMES}
#: The counts the homepage states, per collection, and the transcript count
#: beside them.
COUNT_KEYS = (*COLLECTION_NAMES, "transcripts")

#: The community_base sync source whose synced rows publish what goes with the
#: wiki: the three singletons -- the knowledge graph, the search index and the
#: declared asset paths -- that a database publishes one document apiece. These
#: kinds read :class:`~content.models.SyncedDocument` rows (issue #384); the
#: staged release remains the authority for every other kind until it is
#: retired. The wiki pages themselves are not here: they are knowledge base
#: pages, read by :mod:`content.wiki_reader` (D7.1).
WIKI_SOURCE_SLUG = "dtc-podwiki"
WIKI_SINGLETON_KINDS = ("wiki_graph", "wiki_search", "wiki_assets", "wiki_course_archive")
WIKI_SYNCED_KINDS = WIKI_SINGLETON_KINDS

#: Kinds this module published before their storage moved elsewhere. They are
#: named so a read cannot quietly fall through to the staged release and serve a
#: second authority for a collection that has already cut over.
MOVED_KINDS = frozenset({"wiki"})

#: The sync source whose synced rows publish the editorial collections that
#: have cut over, and the kinds it owns: articles, podcasts and books.
EDITORIAL_SOURCE_SLUG = "dtc-content"
EDITORIAL_SYNCED_KINDS = ("article", "podcast", "book")

#: The sync source whose synced rows publish the people profiles. Profiles are
#: authored under ``people/`` in ``DataTalksClub/content`` alongside the other
#: editorial collections.
PEOPLE_SOURCE_SLUG = "dtc-content"
PEOPLE_KIND = "people"

#: The kind the site's published images are stored under. Their records ride
#: on two sources -- the editorial tree files are ``dtc-content``'s, the
#: profile pictures are ``dtc-main-site``'s -- so, unlike the single-source
#: kinds, the media reader composes across both stamps.
MEDIA_KIND = "media"

#: The site page kinds the editorial source publishes as one row apiece: the
#: podcast platform catalog, the ``/slack`` page and the ``/newsletter`` page.
#: All are authored in the structured content repository and read like every
#: other synced kind; a database that publishes none offers no platforms and
#: no Slack or newsletter page.
SLACK_PAGE_KIND = "slack_page"
NEWSLETTER_PAGE_KIND = "newsletter_page"
CONSULTING_PAGE_KIND = "consulting_page"
#: The Academy pages (one row per page) and the copy they share (one row),
#: authored under ``academy/`` in the same repository.
ACADEMY_PAGE_KIND = "academy_page"
ACADEMY_SHARED_KIND = "academy_shared"
#: The printable worksheets (one row per ``downloads/<slug>.yaml``) the site
#: lists under Resources.
DOWNLOAD_WORKSHEET_KIND = "download_worksheet"
#: The Agent Evaluation Tool Finder's tool database (one row), authored in
#: ``tools/agent-evaluation-tool-finder.yaml``.
AGENT_EVAL_TOOL_FINDER_KIND = "agent_eval_tool_finder"
SITE_PAGE_SYNCED_KINDS = (
    "podcast_platforms",
    SLACK_PAGE_KIND,
    NEWSLETTER_PAGE_KIND,
    CONSULTING_PAGE_KIND,
    OTHER_PROJECTS_KIND,
    ACADEMY_PAGE_KIND,
    ACADEMY_SHARED_KIND,
    DOWNLOAD_WORKSHEET_KIND,
    AGENT_EVAL_TOOL_FINDER_KIND,
)

#: The kind the course catalogue copies are stored under. Each course
#: repository is its own sync source (the parser rejects every other), so --
#: like media, only more so -- the collection composes across all of the
#: sources' stamps. The copy is authored in each repository's ``course.yaml``
#: ``catalog:`` block (issue #384); a database whose course repositories have
#: not declared any publishes no catalogue copies.
COURSE_KIND = "course"

#: Every kind that reads the synced rows, mapped to the source that publishes
#: it: the dispatch ``records`` makes before falling back to the staged
#: release. The multi-source kinds (media, courses) dispatch on their own
#: branches instead. Each kind reads exactly one authority -- never a blend,
#: never a fallback.
SYNCED_KIND_SOURCES = {
    **{kind: EDITORIAL_SOURCE_SLUG for kind in EDITORIAL_SYNCED_KINDS},
    PEOPLE_KIND: PEOPLE_SOURCE_SLUG,
    **{kind: WIKI_SOURCE_SLUG for kind in WIKI_SYNCED_KINDS},
    **{kind: EDITORIAL_SOURCE_SLUG for kind in SITE_PAGE_SYNCED_KINDS},
}


def active_release_id() -> str:
    """The id of the release currently publishing the catalogue, or ``""``.

    One cheap indexed lookup, used as the cache key below. It changes exactly
    when an import activates a new release, which is the only thing that can
    change what the catalogue holds, so a cached read follows an import instead
    of outliving it.

    A missing source or pointer is a genuinely empty catalogue and reads as
    ``""``; a database failure raises, so an outage can never enter the cache
    below disguised as content (ARC-01).
    """

    active = (
        ContentSource.objects.filter(stable_id=PUBLIC_CONTENT_STABLE_ID, enabled=True)
        .values_list("active_release_id", flat=True)
        .first()
    )
    return str(active or "")


def records(kind: str) -> tuple[Record, ...]:
    """Every published record of one kind, in the catalogue's own order.

    A database failure raises here -- the ordinary request-failure path handles
    it -- rather than resolving to an empty catalogue that a retry would then
    serve from cache.
    """

    if kind in MOVED_KINDS:
        return ()
    source_slug = SYNCED_KIND_SOURCES.get(kind)
    if source_slug is None:
        if kind == MEDIA_KIND:
            # The media records are one collection drawn from two sources, so
            # the cache key carries a stamp for each.
            return _synced_media(
                synced_stamp(EDITORIAL_SOURCE_SLUG), synced_stamp(PEOPLE_SOURCE_SLUG)
            )
        if kind == COURSE_KIND:
            # The course catalogue copies are one collection drawn from the
            # course repositories' own sources, so the cache key carries a
            # stamp per repository.
            return _synced_courses(*(synced_stamp(slug) for slug in COURSE_SOURCE_SLUGS))
        return _records(active_release_id(), kind)
    if kind in WIKI_SYNCED_KINDS or kind in SITE_PAGE_SYNCED_KINDS:
        return _synced_records(synced_stamp(source_slug), source_slug, kind)
    if kind == PEOPLE_KIND:
        # An absent people source is an empty profiles collection, answered
        # without reading the authorities its derivation would otherwise draw
        # from. A profile's credits follow three of them -- the editorial
        # collections, and the live events the person spoke at -- so the cache
        # key carries a stamp for each.
        people_stamp = synced_stamp(PEOPLE_SOURCE_SLUG)
        if not people_stamp[0]:
            return ()
        return _people(
            people_stamp,
            synced_stamp(EDITORIAL_SOURCE_SLUG),
            _event_credit_stamp(),
        )
    return _synced_editorial(kind, synced_stamp(source_slug), synced_stamp(PEOPLE_SOURCE_SLUG))


# Shared across workers (intake 81894e85): each worker re-reading these on its
# own five-second clock put the aggregates on most live renders.
_SYNCED_STAMPS_CACHE: TieredTTLCache[Any, dict[str, tuple[int, str]] | tuple[int, str]] = (
    TieredTTLCache(
        "catalogue-synced-stamps",
        # The aggregate reads synced documents and their source's ``is_enabled``
        # only: a social card, sync log or webhook log row no longer replaces
        # every worker's stamps (each public render then paid the aggregate).
        invalidated_by_labels=frozenset(
            {"content.synceddocument", "cb_content_sync.contentsource"}
        ),
    )
)
_EVENT_CREDIT_STAMP_CACHE: TieredTTLCache[str, tuple[int, str, int, str]] = TieredTTLCache(
    "catalogue-event-credit-stamp",
    # One aggregate over ``Event`` rows: a registration, reminder or feedback
    # row in the events app does not move it.
    invalidated_by_labels=frozenset({"events.event"}),
)


def _request_synced_stamps() -> dict[str, tuple[int, str]]:
    def read() -> dict[str, tuple[int, str]]:
        rows = (
            SyncedDocument.objects.filter(source__is_enabled=True)
            .values("source__slug")
            .annotate(total=Count("id"), latest=Max("updated_at"))
        )
        return {
            str(row["source__slug"]): (int(row["total"] or 0), str(row["latest"] or ""))
            for row in rows
        }

    return _SYNCED_STAMPS_CACHE.get_or_compute("all", read)  # type: ignore[return-value]


def synced_stamp(source_slug: str) -> tuple[int, str]:
    """A cheap stamp that moves whenever one source's synced rows could have.

    One aggregate, not a row per record, with the same contract as
    :func:`active_release_id`: it changes exactly when a sync writes the
    source's kinds, so a cached read follows a sync instead of outliving it. A
    database failure raises -- the synced readers refuse to let an outage enter
    the cache disguised as an empty catalogue (ARC-01).

    Within one request the aggregate runs once across all enabled sources:
    public pages fan out to many readers that each re-resolve the same stamps,
    and the per-request memo (``core.request_cache``, bound by
    ``core.middleware.RequestCacheMiddleware``) collapses those into one
    grouped query. Outside a request every call reads live, so a write followed
    by a read in the same process still sees fresh data.
    """

    from core.request_cache import current_memo, memoized

    if current_memo() is not None:
        return memoized("content.catalogue.synced_stamps", _request_synced_stamps).get(
            source_slug, (0, "")
        )

    def read_single() -> tuple[int, str]:
        stamp = SyncedDocument.objects.filter(
            source__slug=source_slug, source__is_enabled=True
        ).aggregate(total=Count("id"), latest=Max("updated_at"))
        return (int(stamp["total"] or 0), str(stamp["latest"] or ""))

    return _SYNCED_STAMPS_CACHE.get_or_compute(("single", source_slug), read_single)  # type: ignore[arg-type, return-value]


@lru_cache(maxsize=16)
def _synced_records(stamp: tuple[int, str], source_slug: str, kind: str) -> tuple[Record, ...]:
    """The synced records of ``kind`` the stamp was built from.

    The query is bound to the stamp the cache key names, so a warmed answer
    cannot outlive the rows it was read from: a sync changes the stamp, and the
    next read rebuilds the entry instead of serving stale pages.

    A zero count is an absent source or an empty one -- an empty collection,
    not a failure -- so it answers without reading rows.

    The row table carries no order column: the order is a catalogue fact, so
    the reader derives it from the records themselves. The editorial kinds come
    back newest first, the rule the reviewed build ordered them by; the profiles
    come back in the A-Z-by-title order the reviewed build listed them in.
    """

    if not stamp[0]:
        return ()
    value_field = "catalogue_metadata" if kind in METADATA_SPLIT_KINDS else "record"
    rows = SyncedDocument.objects.filter(
        source__slug=source_slug,
        content_kind=kind,
        is_published=True,
    ).values_list(value_field, flat=True)
    held = [record for record in rows if isinstance(record, dict) and record]
    if kind in EDITORIAL_SYNCED_KINDS:
        held.sort(
            key=lambda record: (
                str(record.get("published", "")),
                str(record.get("slug", "")),
            ),
            reverse=True,
        )
        if kind == "podcast":
            held = [_podcast_with_canonical_path(record) for record in held]
    elif kind == PEOPLE_KIND:
        held = [_cleaned_body(record) for record in held]
        held.sort(
            key=lambda record: (
                str(record.get("title", "")).casefold(),
                str(record.get("slug", "")),
            )
        )
    elif kind in {ACADEMY_PAGE_KIND, ACADEMY_SHARED_KIND}:
        held = [_academy_page_links(record) for record in held]
    elif kind == "wiki_graph":
        for record in held:
            validate_wiki_graph(record)
    return tuple(held)


@lru_cache(maxsize=128)
def _synced_full_record_by_slug(
    stamp: tuple[int, str], source_slug: str, kind: str, slug: str
) -> Record | None:
    """Load one full ``SyncedDocument.record`` by slug on demand.

    Detail pages call this instead of pulling every body/transcript/archive
    blob into worker memory during catalogue list loads.
    """

    if not stamp[0] or not slug:
        return None
    raw = (
        SyncedDocument.objects.filter(
            source__slug=source_slug,
            content_kind=kind,
            is_published=True,
            slug=slug,
        )
        .values_list("record", flat=True)
        .first()
    )
    if not isinstance(raw, dict):
        return None
    if kind in {"article", PEOPLE_KIND}:
        return _cleaned_body(raw)
    if kind == "podcast":
        return _podcast_with_canonical_path(raw)
    return dict(raw)


@lru_cache(maxsize=128)
def _synced_full_record_by_path(
    stamp: tuple[int, str], source_slug: str, kind: str, public_path: str
) -> Record | None:
    """Load one full ``SyncedDocument.record`` by canonical ``public_path``."""

    if not stamp[0] or not public_path:
        return None
    raw = (
        SyncedDocument.objects.filter(
            source__slug=source_slug,
            content_kind=kind,
            is_published=True,
            public_path=public_path,
        )
        .values_list("record", flat=True)
        .first()
    )
    if not isinstance(raw, dict):
        return None
    if kind in {"article", PEOPLE_KIND}:
        return _cleaned_body(raw)
    if kind == "podcast":
        return _podcast_with_canonical_path(raw)
    return dict(raw)


@lru_cache(maxsize=128)
def _synced_editorial_detail(
    kind: str,
    content_stamp: tuple[int, str],
    people_stamp: tuple[int, str],
    *,
    slug: str = "",
    public_path: str = "",
) -> Record | None:
    """One full editorial record with derived image and byline credits."""

    if not content_stamp[0]:
        return None
    raw = (
        _synced_full_record_by_path(content_stamp, EDITORIAL_SOURCE_SLUG, kind, public_path)
        if public_path
        else _synced_full_record_by_slug(content_stamp, EDITORIAL_SOURCE_SLUG, kind, slug)
    )
    if raw is None:
        return None
    from . import public_records

    people_by_slug = {
        person["slug"]: person
        for person in _synced_records(people_stamp, PEOPLE_SOURCE_SLUG, PEOPLE_KIND)
    }
    derive = {
        "article": public_records.article_record,
        "book": public_records.book_record,
        "podcast": public_records.podcast_record,
    }[kind]
    return derive(raw, people_by_slug)


def _podcast_with_canonical_path(record: Record) -> Record:
    """An episode record whose ``public_path`` is the one its numbers name.

    An episode's address is a function of its season, episode and slug
    (``content.podcast_routes``), so the read model derives it rather than
    trusting the path a row was synced with: a URL scheme change reaches every
    page, link and sitemap entry at deploy, before the next content sync.
    """

    season, episode, slug = record.get("season"), record.get("episode"), record.get("slug")
    if not (isinstance(season, int) and isinstance(episode, int) and isinstance(slug, str)):
        return record
    return {
        **record,
        "public_path": podcast_canonical_path(season=season, episode=episode, slug=slug),
    }


@lru_cache(maxsize=8)
def _synced_editorial(
    kind: str, content_stamp: tuple[int, str], people_stamp: tuple[int, str]
) -> tuple[Record, ...]:
    """The published editorial records of ``kind``, derived from the synced rows.

    The parser records carry what their source authors; the fields that are
    derivations of *other* collections -- the public image address, the byline
    credits resolved against the profiles -- are derived here, at read time, so
    they follow the people records instead of a snapshot of them. The credits
    resolve against the same synced people rows the profile pages read.
    """

    if not content_stamp[0]:
        return ()
    from . import public_records

    people_by_slug = {
        person["slug"]: person
        for person in _synced_records(people_stamp, PEOPLE_SOURCE_SLUG, PEOPLE_KIND)
    }
    derive = {
        "article": public_records.article_record,
        "book": public_records.book_record,
        "podcast": public_records.podcast_record,
    }[kind]
    return tuple(
        derive(record, people_by_slug)
        for record in _synced_records(content_stamp, EDITORIAL_SOURCE_SLUG, kind)
    )


@lru_cache(maxsize=64)
def _records(release_id: str, kind: str) -> tuple[Record, ...]:
    """Every published record of ``kind`` in the release the key names.

    The query is bound to the exact release the cache key names. Releases are
    immutable published snapshots, so a key's answer cannot drift: an
    activation racing the row read leaves the request finishing on the release
    it resolved, and a rollback to a release seen before answers from an entry
    that is still true.  Re-resolving the *current* pointer inside the query
    instead was the defect this binding removed -- content from release B
    could be built, and cached, under a key that was read as A.

    An empty key is an absent active pointer -- an empty catalogue, not a
    failure -- so it answers without touching the database.

    The order is the one stored beside each record. It is editorial -- newest
    first, season order, the sequence a hub lists in -- and no key the rows
    happen to sort by carries it.
    """

    if not release_id:
        return ()
    rows = list(
        ContentDocument.objects.filter(
            content_kind=kind,
            is_published=True,
            # The cache key is the release id as text; the lookup wants it as
            # the UUID it names.
            release_id=UUID(release_id),
        ).values_list("adapter_metadata", flat=True)
    )
    held = [
        (int((row or {}).get("position") or 0), (row or {}).get("record") or {}) for row in rows
    ]
    held.sort(key=lambda item: item[0])
    return tuple(record for _position, record in held)


def singleton(kind: str) -> Record:
    """The one record of a kind the catalogue publishes exactly one of.

    The wiki graph, the search index, the platform links and the route manifest
    are one document apiece rather than a collection of one. A database that
    publishes none gives an empty mapping, which every reader treats as absent.
    """

    held = records(kind)
    return held[0] if held else {}


def _by_slug(collection: tuple[Record, ...], slug: str) -> Record | None:
    return next((record for record in collection if record.get("slug") == slug), None)


def _cleaned_body(record: Record) -> Record:
    copied = dict(record)
    raw_blocks = record.get("blocks")
    if not isinstance(raw_blocks, (list, tuple)):
        return copied
    blocks: list[Any] = []
    for raw_block in raw_blocks:
        if not isinstance(raw_block, dict):
            blocks.append(raw_block)
            continue
        block = dict(raw_block)
        text = block.get("text")
        if isinstance(text, str):
            block["text"] = strip_leaked_target_attributes(text, published_body=True)
        blocks.append(block)
    copied["blocks"] = blocks
    return copied


def articles() -> tuple[Record, ...]:
    """Every published article, newest first."""

    return records("article")


def feed_articles(stamp: tuple[int, str]) -> tuple[Record, ...]:
    """Fetch the newest ten article bodies together, in catalogue order."""

    summaries = _synced_records(stamp, EDITORIAL_SOURCE_SLUG, "article")[:10]
    if not summaries:
        return ()
    slugs = [str(summary["slug"]) for summary in summaries]
    rows = SyncedDocument.objects.filter(
        source__slug=EDITORIAL_SOURCE_SLUG,
        content_kind="article",
        is_published=True,
        slug__in=slugs,
    ).values_list("slug", "record")
    bodies: dict[str, Record] = {}
    for slug, record in rows:
        if slug not in bodies and isinstance(record, dict):
            bodies[slug] = _cleaned_body(record)
    return tuple(bodies.get(slug, summary) for slug, summary in zip(slugs, summaries, strict=True))


def home_article() -> Record | None:
    """The newest article an editor has not kept off the homepage, or ``None``."""

    return next((a for a in articles() if a.get("show_on_home", True)), None)


def article(slug: str) -> Record | None:
    """One article (with full body blocks), or ``None`` when unpublished."""

    return _synced_editorial_detail(
        "article",
        synced_stamp(EDITORIAL_SOURCE_SLUG),
        synced_stamp(PEOPLE_SOURCE_SLUG),
        slug=slug,
    )


def _event_credit_stamp() -> tuple[int, str, int, str]:
    """A cheap stamp that moves whenever a speaker credit could have.

    One aggregate over the event identities and one over their content rows,
    not a row per event. A speaker's credit is read from the content row's
    speakers and links, and the import replaces both as a set whenever a
    re-ingest changes any of them, which saves the content row and moves this
    stamp; the identity aggregate covers the lifecycle and public-path changes
    that decide whether the credit reaches a page at all. Reading all 421
    events on the way to every request, just to decide whether the profile
    records are still valid, costs far more than rebuilding them on the rare
    occasion this changes.

    A database failure raises: the events are one of the authorities the
    profiles are derived from, and an outage must never enter the cache
    disguised as people with no talks (ARC-01).

    Within one request the aggregate runs once: it is memoized through the
    per-request memo (``core.request_cache``) like :func:`synced_stamp`.
    Outside a request every call reads live.
    """

    from community_base.events.models import Event

    from core.request_cache import memoized

    def read() -> tuple[int, str, int, str]:
        # Identity and content are one shared row now (#412), so the events and
        # content stamps are the same aggregate; the four-tuple stays because it is
        # the cache key the callers hold.
        events = Event.objects.aggregate(total=Count("id"), latest=Max("updated_at"))
        return (
            int(events["total"] or 0),
            str(events["latest"] or ""),
            int(events["total"] or 0),
            str(events["latest"] or ""),
        )

    return memoized(
        "content.catalogue.event_credit_stamp",
        lambda: _EVENT_CREDIT_STAMP_CACHE.get_or_compute("event_credit", read),
    )


def people() -> tuple[Record, ...]:
    """Every published profile, with its work credits derived at read time."""

    return records(PEOPLE_KIND)


@lru_cache(maxsize=2)
def _people(
    people_stamp: tuple[int, str],
    editorial_stamp: tuple[int, str],
    event_stamp: tuple[int, str],
) -> tuple[Record, ...]:
    """Profiles, cached on the three things that can change what they say.

    The parser records carry who a person is; the work they are credited with
    is a derivation of the article, book, podcast and event records, so it is
    composed here in one pass over the sources (see
    :func:`~content.public_records.person_relationships`) rather than stored as
    a snapshot that a new episode or a withdrawn event would silently stale.

    A credit an authority does not publish -- an author key with no profile, a
    guest who never had one -- credits no one, rather than exposing a source
    key as if it were a person's name.
    """

    if not people_stamp[0]:
        return ()
    from . import public_records

    people_records = _synced_records(people_stamp, PEOPLE_SOURCE_SLUG, PEOPLE_KIND)
    relationships = public_records.person_relationships(
        _synced_records(editorial_stamp, EDITORIAL_SOURCE_SLUG, "article"),
        _synced_records(editorial_stamp, EDITORIAL_SOURCE_SLUG, "book"),
        _synced_records(editorial_stamp, EDITORIAL_SOURCE_SLUG, "podcast"),
        _published_event_records(),
        people_slugs={record["slug"] for record in people_records},
    )
    return tuple(
        public_records.person_record(record, relationships.get(record["slug"], ()))
        for record in people_records
    )


def _published_event_records() -> tuple[Record, ...]:
    """The published event records the speaker credits are derived from."""

    from events.queries import published_event_records

    return published_event_records()


def person(slug: str) -> Record | None:
    """One profile, or ``None`` when the catalogue does not publish it."""

    return people_by_slug().get(slug)


_people_by_slug_cache: tuple[tuple[Record, ...], dict[str, Record]] | None = None
_people_by_path_cache: tuple[tuple[Record, ...], dict[str, Record]] | None = None


def people_by_slug() -> dict[str, Record]:
    """Profiles indexed by the source key a credit names them with.

    Cached across requests on the ``people()`` tuple identity so repeated
    lookups across requests do not rebuild the full dict.
    """

    global _people_by_slug_cache
    records = people()
    cached = _people_by_slug_cache
    if cached is not None and cached[0] is records:
        return cached[1]
    index = {person["slug"]: person for person in records if "slug" in person}
    _people_by_slug_cache = (records, index)
    return index


_PERSON_PATHS_CACHE: SharedTTLCache[tuple[int, str], dict[str, str]] = SharedTTLCache(
    "catalogue-person-paths",
    ttl_seconds=3600,
)


def person_paths_by_slug() -> dict[str, str]:
    """Profile paths indexed by the source key used in speaker credits.

    The people source stamp invalidates both cache tiers after a sync. Reading
    only route columns keeps this lookup independent of work credit derivation.
    """

    return _person_paths_by_slug(synced_stamp(PEOPLE_SOURCE_SLUG))


@lru_cache(maxsize=2)
def _person_paths_by_slug(stamp: tuple[int, str]) -> dict[str, str]:
    if not stamp[0]:
        return {}

    def read() -> dict[str, str]:
        rows = (
            SyncedDocument.objects.filter(
                source__slug=PEOPLE_SOURCE_SLUG,
                source__is_enabled=True,
                content_kind=PEOPLE_KIND,
                is_published=True,
            )
            .order_by()
            .values_list("slug", "public_path")
        )
        return {slug: path for slug, path in rows if slug and path}

    return _PERSON_PATHS_CACHE.get_or_compute(stamp, read)


@lru_cache(maxsize=2)
def _raw_people_lookup(
    people_stamp: tuple[int, str],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Raw synced people metadata indexed by slug, public_path, and lowercased title.

    Reads only ``SyncedDocument`` rows of ``content_kind="people"`` (never
    articles, books, podcasts, or events) and projects only the lightweight
    identity/avatar fields needed for social cards and credits.
    """

    if not people_stamp[0]:
        return ({}, {}, {})
    rows = SyncedDocument.objects.filter(
        source__slug=PEOPLE_SOURCE_SLUG,
        content_kind=PEOPLE_KIND,
        is_published=True,
    ).values_list(
        "record__slug",
        "record__title",
        "record__public_path",
        "record__image_source",
    )
    entries: list[dict[str, Any]] = []
    for slug, title, public_path, image_source in rows:
        image_path = (
            "/" + image_source.lstrip("/") if isinstance(image_source, str) and image_source else ""
        )
        entries.append(
            {
                "slug": str(slug or ""),
                "title": str(title or ""),
                "public_path": str(public_path or ""),
                "image_path": image_path,
                "media_available": bool(image_path),
            }
        )
    entries.sort(key=lambda entry: (entry["title"].casefold(), entry["slug"]))
    by_slug: dict[str, dict[str, Any]] = {}
    by_path: dict[str, dict[str, Any]] = {}
    by_name: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if entry["slug"]:
            by_slug[entry["slug"]] = entry
        if entry["public_path"]:
            by_path[entry["public_path"]] = entry
        lower_title = entry["title"].strip().lower()
        if lower_title and lower_title not in by_name:
            by_name[lower_title] = entry
    return (by_slug, by_path, by_name)


def raw_people_indexes() -> tuple[
    dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]
]:
    """Return ``(by_slug, by_path, by_name)`` from raw people rows without event queries."""

    return _raw_people_lookup(synced_stamp(PEOPLE_SOURCE_SLUG))


@lru_cache(maxsize=2)
def _chip_people(
    people_stamp: tuple[int, str],
) -> tuple[Record, ...]:
    """Profiles for guest/chip composition, without work credits or event reads.

    Podcast episode pages, hub cards and person chips only draw a person's
    name, profile path, portrait and bio summary/links -- never the work
    credits (``relationships``/``roles``) that :func:`_people` derives from
    the article, book, podcast and event collections.  Deriving those credits
    reads every published event (with sponsors, hosts and registration
    counts) on the way to every podcast render, which is what keeps origin
    episode renders over budget.  This reads only the people rows themselves
    (already stamp-cached via :func:`_synced_records`) and derives the same
    portrait fields :func:`person_record` does, so chips and guests keep
    their faces and bios with no event queries at all.
    """

    if not people_stamp[0]:
        return ()
    from . import public_records

    held: list[Record] = []
    for record in _synced_records(people_stamp, PEOPLE_SOURCE_SLUG, PEOPLE_KIND):
        derived = dict(record)
        image_path = public_records.image_public_path(record)
        derived["image_path"] = image_path
        derived["media_available"] = bool(image_path)
        held.append(derived)
    return tuple(held)


def chip_people_by_slug() -> dict[str, Record]:
    """Lightweight people index for chips/guests (no event reads).

    Same per-request memo contract as :func:`people_by_slug`, but backed by
    :func:`_chip_people` instead of :func:`people`, so podcast renders never
    trigger the event-backed credit derivation the chips they draw do not
    read.
    """

    from core.request_cache import memoized

    return memoized(
        "content.catalogue.chip_people_by_slug",
        lambda: {
            person["slug"]: person
            for person in _chip_people(synced_stamp(PEOPLE_SOURCE_SLUG))
            if "slug" in person
        },
    )


def chip_people_by_path() -> dict[str, Record]:
    """Lightweight people index by canonical address (no event reads)."""

    from core.request_cache import memoized

    return memoized(
        "content.catalogue.chip_people_by_path",
        lambda: {
            person["public_path"]: person
            for person in _chip_people(synced_stamp(PEOPLE_SOURCE_SLUG))
            if "public_path" in person
        },
    )


def people_by_path() -> dict[str, Record]:
    """Profiles indexed by their own canonical address.

    A composed credit -- a podcast guest, an event speaker -- may carry no
    source key, so its profile link is the second way home.
    """

    global _people_by_path_cache
    records = people()
    cached = _people_by_path_cache
    if cached is not None and cached[0] is records:
        return cached[1]
    index = {person["public_path"]: person for person in records if "public_path" in person}
    _people_by_path_cache = (records, index)
    return index


def podcasts() -> tuple[Record, ...]:
    """Every published episode, in the catalogue's own order.

    This is not the order the pages list episodes in. Season and episode
    numbering is a podcast fact rather than a catalogue one, so
    :func:`content.podcast_content.ordered_podcasts` decides that.
    """

    return records("podcast")


def podcast(slug: str) -> Record | None:
    """One episode (with full transcript), or ``None`` when unpublished."""

    return _synced_editorial_detail(
        "podcast",
        synced_stamp(EDITORIAL_SOURCE_SLUG),
        synced_stamp(PEOPLE_SOURCE_SLUG),
        slug=slug,
    )


def podcast_transcript_bundle(season: int, episode: int) -> tuple[Record | None, Record | None]:
    """Lightweight route metadata plus full transcript record, from one stamp.

    Both halves are read under the single ``synced_stamp`` resolved on entry,
    so the precomputed ``transcript_chapters``/``transcript_minutes``/
    ``transcript_max_seconds`` in the metadata always describe the full
    ``record`` blob returned beside them.  Reading the two public helpers
    separately could straddle a sync (old metadata with a new transcript),
    which would stale the chapter ticks the transcript page derives from the
    metadata.  Same published filter, canonical paths and invalidation as
    the separate helpers.
    """

    stamp = synced_stamp(EDITORIAL_SOURCE_SLUG)
    route: Record | None = next(
        (
            candidate
            for candidate in _synced_records(stamp, EDITORIAL_SOURCE_SLUG, "podcast")
            if candidate.get("season") == season and candidate.get("episode") == episode
        ),
        None,
    )
    if route is None:
        return None, None
    slug = route.get("slug")
    if not isinstance(slug, str) or not slug:
        return route, None
    raw = _synced_full_record_by_slug(stamp, EDITORIAL_SOURCE_SLUG, "podcast", slug)
    if raw is None:
        return route, None
    from . import public_records

    derived = dict(raw)
    image_path = public_records.image_public_path(raw)
    derived["image_path"] = image_path
    derived["media_available"] = bool(image_path)
    return route, derived


def podcast_path_for_slug(slug: str) -> str | None:
    """Resolve a redirect from the episode metadata without loading its transcript."""

    return _podcast_path_for_slug(synced_stamp(EDITORIAL_SOURCE_SLUG), slug)


def podcast_route_records() -> tuple[Record, ...]:
    """Episode metadata with canonical paths, before deriving guest and image fields."""

    return _synced_records(synced_stamp(EDITORIAL_SOURCE_SLUG), EDITORIAL_SOURCE_SLUG, "podcast")


@lru_cache(maxsize=256)
def _podcast_path_for_slug(stamp: tuple[int, str], slug: str) -> str | None:
    if not stamp[0]:
        return None
    metadata = (
        SyncedDocument.objects.filter(
            source__slug=EDITORIAL_SOURCE_SLUG,
            content_kind="podcast",
            is_published=True,
            slug=slug,
        )
        .values_list("catalogue_metadata", flat=True)
        .first()
    )
    if metadata is None:
        return None
    if isinstance(metadata, dict) and metadata.get("public_path"):
        return str(_podcast_with_canonical_path(metadata)["public_path"])
    record = _synced_full_record_by_slug(stamp, EDITORIAL_SOURCE_SLUG, "podcast", slug)
    return str(record["public_path"]) if record is not None else None


def podcast_platforms() -> tuple[Record, ...]:
    """The listening platforms the show publishes, in the offered order."""

    return tuple(singleton("podcast_platforms").get("platforms", ()))


def slack_page() -> Record | None:
    """The ``/slack`` page's record, or ``None`` when no row publishes it."""

    held = records(SLACK_PAGE_KIND)
    return held[0] if held else None


def agent_eval_tool_finder() -> Record | None:
    """The Agent Evaluation Tool Finder's record, or ``None`` when no row publishes it."""

    held = records(AGENT_EVAL_TOOL_FINDER_KIND)
    return held[0] if held else None


def newsletter_page() -> Record | None:
    """The ``/newsletter`` page's record, or ``None`` when no row publishes it."""

    held = records(NEWSLETTER_PAGE_KIND)
    return held[0] if held else None


def consulting_page() -> Record | None:
    """The published consulting landing page, if the editorial source has one."""

    held = records(CONSULTING_PAGE_KIND)
    return held[0] if held else None


def download_worksheets() -> tuple[Record, ...]:
    """Every published printable worksheet."""

    return tuple(records(DOWNLOAD_WORKSHEET_KIND))


def public_worksheet_fallback_enabled() -> bool:
    """Whether the ungated PDF and optional signup are explicitly enabled."""

    return not settings.DOWNLOADS_CATALOG_ENABLED and not settings.DOWNLOADS_GATE_LEGACY_PDF


def download_worksheet(slug: str) -> Record | None:
    """The published printable worksheet for this resource, if any."""

    return next(
        (record for record in records(DOWNLOAD_WORKSHEET_KIND) if record.get("slug") == slug),
        None,
    )


_ACADEMY_PAGE_LINK = re.compile(
    r"(?<![\w.-])((?:https://(?:www\.)?datatalks\.club)?/academy"
    r"(?:/[a-z0-9][a-z0-9-]*){0,2})/(?=$|[?#\s)\"'])"
)


def _academy_page_links(value: Any) -> Any:
    """Use website URLs in imported Academy copy and nested navigation data."""
    if isinstance(value, str):
        return _ACADEMY_PAGE_LINK.sub(r"\1", value)
    if isinstance(value, dict):
        return {key: _academy_page_links(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_academy_page_links(item) for item in value]
    return value


def academy_pages() -> tuple[Record, ...]:
    """Every published Academy page, in path order."""

    return tuple(
        sorted(records(ACADEMY_PAGE_KIND), key=lambda record: str(record.get("public_path", "")))
    )


def academy_page(public_path: str, pages: tuple[Record, ...] | None = None) -> Record | None:
    """The Academy page published at ``public_path``, or ``None``.

    Pass ``pages`` to look the page up in a tuple ``academy_pages()`` already
    returned, instead of fetching and sorting the pages again.
    """

    return next(
        (
            record
            for record in (academy_pages() if pages is None else pages)
            if str(record.get("public_path", "")).rstrip("/") == public_path.rstrip("/")
        ),
        None,
    )


def academy_shared() -> Record:
    """The copy the Academy pages share, or an empty mapping when none is published."""

    return singleton(ACADEMY_SHARED_KIND)


def books() -> tuple[Record, ...]:
    """The Book of the Week archive, newest first."""

    return records("book")


def book(slug: str) -> Record | None:
    """One book (with full Q&A archive), or ``None`` when unpublished."""

    return _synced_editorial_detail(
        "book",
        synced_stamp(EDITORIAL_SOURCE_SLUG),
        synced_stamp(PEOPLE_SOURCE_SLUG),
        slug=slug,
    )


def book_at(public_path: str) -> Record | None:
    """The book published at ``public_path`` (with full Q&A archive), or ``None``.

    A book's source slug carries its week's date and its public path does not
    (``content.book_routes``), so the page resolves by the address it answers at.
    """

    return _synced_editorial_detail(
        "book",
        synced_stamp(EDITORIAL_SOURCE_SLUG),
        synced_stamp(PEOPLE_SOURCE_SLUG),
        public_path=public_path,
    )


def wiki_graph() -> Record:
    """The wiki knowledge graph, checked before it can reach a page.

    The graph is drawn as links a reader can follow, so its destinations are
    validated when ``_synced_records`` loads the row: a stored graph that
    breaks the contract is a refusal rather than something the page renders and
    hopes about. An un-ingested database publishes no graph, and an empty
    mapping passes validation as the absence it is.
    """

    return singleton("wiki_graph")


def wiki_search() -> Record:
    """The wiki search index the hub and the JSON route read."""

    return singleton("wiki_search")


def wiki_asset_paths() -> frozenset[str]:
    """The wiki asset paths the synced ``wiki_assets`` row declares.

    The asset bytes are a design file that ships with the app; what the database
    owns is whether the wiki publishes it at all, so the route asks here before
    handing anything over.
    """

    declared = singleton("wiki_assets").get("wiki_assets", {})
    return frozenset(declared) if isinstance(declared, dict) else frozenset()


def wiki_course_archive() -> Record:
    """The retired companion archive's pages that have no native equivalent.

    The synced ``wiki_course_archive`` row names the course-wiki notes and the
    skill page the GitHub Pages archive publishes; an un-ingested database
    names none, which every reader treats as absent.
    """

    return singleton("wiki_course_archive")


def courses() -> tuple[Record, ...]:
    """The course records the catalogue publishes.

    The catalogue copy -- one record per edition a course repository declares
    in its ``course.yaml`` ``catalog:`` block -- is the synced rows the course
    parsers write, merged across the repositories and read in the reviewed
    order: the editions still running first, then A-Z by title. The course
    pages themselves are database rows of their own; these are the catalogue's
    own copies, kept for the route inventory that checks the two agree.
    """

    return records(COURSE_KIND)


@lru_cache(maxsize=4)
def _synced_collection_counts(
    editorial_stamp: tuple[int, str],
    people_stamp: tuple[int, str],
    course_stamps: tuple[tuple[int, str], ...],
) -> dict[str, int]:
    """Count published synced collections directly in SQL without loading JSONB bodies."""

    del editorial_stamp, people_stamp, course_stamps
    counts = {
        "articles": 0,
        "podcasts": 0,
        "books": 0,
        "people": 0,
        "courses": 0,
        "media": 0,
        "transcripts": 0,
    }
    course_slugs = frozenset(COURSE_SOURCE_SLUGS)
    rows = (
        SyncedDocument.objects.filter(source__is_enabled=True, is_published=True)
        .values("source__slug", "content_kind")
        .annotate(
            total=Count("id"),
            transcripts=Count(
                "id",
                filter=Q(content_kind="podcast", catalogue_metadata__has_transcript=True),
            ),
        )
    )
    for row in rows:
        slug = str(row["source__slug"])
        kind = str(row["content_kind"])
        total = int(row["total"] or 0)
        if slug == EDITORIAL_SOURCE_SLUG:
            if kind == "article":
                counts["articles"] += total
            elif kind == "podcast":
                counts["podcasts"] += total
                counts["transcripts"] += int(row["transcripts"] or 0)
            elif kind == "book":
                counts["books"] += total
            elif kind == MEDIA_KIND:
                counts["media"] += total
        if slug == PEOPLE_SOURCE_SLUG:
            if kind == PEOPLE_KIND:
                counts["people"] += total
            elif kind == MEDIA_KIND and slug != EDITORIAL_SOURCE_SLUG:
                counts["media"] += total
        if slug in course_slugs and kind == COURSE_KIND:
            counts["courses"] += total
    return counts


def collection_counts() -> dict[str, int]:
    """How many records each collection actually publishes.

    The homepage states these totals. They are counted from the published rows
    in SQL -- without deserializing full JSONB bodies or transcripts -- so a
    cold homepage render never pulls ~2,240 blobs into worker RAM. A database
    publishing nothing reports a zero for every collection rather than a
    missing key.
    """

    synced = _synced_collection_counts(
        synced_stamp(EDITORIAL_SOURCE_SLUG),
        synced_stamp(PEOPLE_SOURCE_SLUG),
        tuple(synced_stamp(slug) for slug in COURSE_SOURCE_SLUGS),
    )
    held = {
        **synced,
        "wiki": wiki_reader.wiki_sync_stamp()[0],
    }
    return {key: held[key] for key in COUNT_KEYS}


def media() -> tuple[Record, ...]:
    """Every published site image, in path order.

    The records are the synced rows the media parser writes -- the editorial
    tree files and the profile pictures -- read from their two sources and
    merged by key. The staged release's stored order carried no reader-visible
    meaning (the route resolves by lookup, the counts by length), so the
    derived collection reads in the order the records name themselves by.
    """

    return records(MEDIA_KIND)


def media_at(public_path: str) -> Record | None:
    """The media record a request addresses, or ``None`` when none is published.

    With ``CATALOGUE_MEDIA_INDEX_BACKGROUND_REFRESH`` on (production), an image
    request reads the process's last built index and never queries: the sync
    stamps are re-checked, and the index rebuilt after a sync, on a background
    thread (:class:`_MediaIndexHolder`, intake fb007a68).  Off (the test
    settings), every call follows the live stamps as before.
    """

    if getattr(settings, "CATALOGUE_MEDIA_INDEX_BACKGROUND_REFRESH", False):
        return _MEDIA_INDEX_HOLDER.lookup(public_path)
    return _current_media_index().get(public_path)


def _current_media_index() -> dict[str, Record]:
    return _media_index(synced_stamp(EDITORIAL_SOURCE_SLUG), synced_stamp(PEOPLE_SOURCE_SLUG))


class _MediaIndexHolder:
    """The last built media index of this process, refreshed off the request.

    Every image request resolves its record here.  Before, the lookup keyed
    the index on the editorial and people sync stamps, so any editorial sync
    -- an article edit, not an image -- made the next image request in each
    worker rebuild the whole index (about 14 standby statements and 100+ ms
    CPU, 75 of 225 image requests on 9 Dec).

    * The first call in a process builds synchronously (the gunicorn warm-up
      makes that call before the worker takes traffic).
    * Afterwards a call answers from the held index.  When the last stamp
      check is older than ``REFRESH_SECONDS`` it starts one background thread
      that reads the stamps and rebuilds only if they moved.
    * A path the held index does not know is re-checked synchronously at most
      every ``MISS_RECHECK_SECONDS``, so an image published by a sync a moment
      ago is not answered with a 404 until the next refresh.
    * A write in this process to a model the index is built from (a synced
      document; the registered TTL-cache hook) or a test reset marks the index
      dirty, and the next call rebuilds synchronously.  Other ``content``
      writes do not: a web replica stores social cards and episode pictures
      on requests, and when that dirtied the index the next image request
      rebuilt it inline (db_n 14-15 after the 10 Dec deploy).
    """

    REFRESH_SECONDS = 30.0
    MISS_RECHECK_SECONDS = 5.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._build_lock = threading.Lock()
        self._index: dict[str, Record] | None = None
        self._stamps: tuple[tuple[int, str], tuple[int, str]] | None = None
        self._checked_at = 0.0
        self._dirty = False
        self._refreshing = False
        # A synced document or its source's ``is_enabled``: the sync and
        # webhook log rows in ``cb_content_sync`` never change an image record.
        self.invalidated_by_models = frozenset(
            {("content", "synceddocument"), ("cb_content_sync", "contentsource")}
        )
        self.invalidated_by_apps: frozenset[str] = frozenset()
        from core.ttl_cache import _registered_caches, _registry_lock

        with _registry_lock:
            _registered_caches.append(self)

    # The core.ttl_cache registry protocol: a write to a synced document in this
    # process, or the suite's reset between tests, marks the index dirty.
    def clear(self) -> None:
        with self._lock:
            self._dirty = True

    def matches_model(self, sender: type[Any]) -> bool:
        meta = getattr(sender, "_meta", None)
        if meta is None:
            return False
        return (
            meta.app_label in self.invalidated_by_apps
            or (meta.app_label, meta.model_name) in self.invalidated_by_models
        )

    def invalidate_for_write(self) -> None:
        self.clear()

    def lookup(self, public_path: str) -> Record | None:
        with self._lock:
            index = self._index
            dirty = self._dirty
            age = time.monotonic() - self._checked_at
        if index is None or dirty:
            return self.refresh().get(public_path)
        record = index.get(public_path)
        if record is None and age > self.MISS_RECHECK_SECONDS:
            return self.refresh().get(public_path)
        if age > self.REFRESH_SECONDS:
            self._start_background_refresh()
        return record

    def refresh(self) -> dict[str, Record]:
        """Read the stamps and rebuild the index if they moved; return the index."""

        with self._build_lock:
            stamps = (synced_stamp(EDITORIAL_SOURCE_SLUG), synced_stamp(PEOPLE_SOURCE_SLUG))
            with self._lock:
                current = self._index
                unchanged = current is not None and stamps == self._stamps and not self._dirty
            index = current if unchanged and current is not None else _media_index(*stamps)
            with self._lock:
                self._index = index
                self._stamps = stamps
                self._checked_at = time.monotonic()
                self._dirty = False
            return index

    def _start_background_refresh(self) -> None:
        with self._lock:
            if self._refreshing:
                return
            self._refreshing = True
        try:
            threading.Thread(
                target=self._background_refresh, name="media-index-refresh", daemon=True
            ).start()
        except RuntimeError:
            with self._lock:
                self._refreshing = False

    def _background_refresh(self) -> None:
        from django.db import connections

        try:
            self.refresh()
        except Exception:
            logger.warning("media index background refresh failed", exc_info=True)
            with self._lock:
                # Try again on a later request rather than on every one.
                self._checked_at = time.monotonic()
        finally:
            with self._lock:
                self._refreshing = False
            connections.close_all()


_MEDIA_INDEX_HOLDER = _MediaIndexHolder()


@lru_cache(maxsize=2)
def _synced_media(
    editorial_stamp: tuple[int, str], people_stamp: tuple[int, str]
) -> tuple[Record, ...]:
    """The published media records of the two sources the stamps name.

    An absent source publishes no media of its own; both absent is an empty
    collection, not a failure. Each source's rows follow its own stamp, so a
    sync to either side rebuilds the merged answer.
    """

    if EDITORIAL_SOURCE_SLUG == PEOPLE_SOURCE_SLUG:
        held = list(_synced_records(editorial_stamp, EDITORIAL_SOURCE_SLUG, MEDIA_KIND))
    else:
        held = [
            *_synced_records(editorial_stamp, EDITORIAL_SOURCE_SLUG, MEDIA_KIND),
            *_synced_records(people_stamp, PEOPLE_SOURCE_SLUG, MEDIA_KIND),
        ]
    held.sort(key=lambda record: str(record.get("record_key", "")))
    return tuple(held)


@lru_cache(maxsize=2)
def _synced_courses(*stamps: tuple[int, str]) -> tuple[Record, ...]:
    """The published course records of the sources the stamps name.

    An absent repository publishes no catalogue copy of its own; all absent is
    an empty collection, not a failure. Each repository's rows follow its own
    stamp, so a sync to any one side rebuilds the merged answer. The order is
    the reviewed build's: unfinished editions first, then A-Z by title, then
    slug. An edition slug two repositories both declare is an authoring
    defect, not a quiet double count -- the read fails closed on it, as the
    reviewed build did.
    """

    held = [
        record
        for stamp, source_slug in zip(stamps, COURSE_SOURCE_SLUGS, strict=True)
        for record in _synced_records(stamp, source_slug, COURSE_KIND)
    ]
    slugs = [str(record.get("slug", "")) for record in held]
    if len(slugs) != len(set(slugs)):
        raise ValueError("course catalogue: duplicate edition slug across repositories")
    held.sort(
        key=lambda record: (
            bool(record.get("finished", False)),
            str(record.get("title", "")).casefold(),
            str(record.get("slug", "")),
        )
    )
    return tuple(held)


@lru_cache(maxsize=2)
def _media_index(
    editorial_stamp: tuple[int, str], people_stamp: tuple[int, str]
) -> dict[str, Record]:
    """Media records by their public path.

    Every image on the site is one lookup here, so the index is built with the
    records rather than scanned for each request.
    """

    return {
        record["public_path"]: record
        for record in _synced_media(editorial_stamp, people_stamp)
        if "public_path" in record
    }
