"""What a wiki topic or a podcast episode points a reader to, sorted by kind.

A wiki page's body links and an episode's knowledge-graph neighbours name
events, articles and books by public path.  They used to be drawn as one
"Read more" list of bare titles with a kind word in front ("Event  Tracking and
personalizing AI agents…"), which read as neither links nor a list a reader
could act on.  This sorts those paths into the site's own records, so each
kind is drawn with the card that kind already has everywhere else: an event
as the /events timeline card (picture, date, title), an article as the /blog
row and a book as the /books row.

A path the database publishes nothing for is dropped: a card needs a record.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from . import catalogue
from .event_content import EventDateGroup, event_groups, event_timeline_groups


@dataclass(frozen=True, slots=True)
class TopicReading:
    """The events, articles and books a page points to, each kind in its order."""

    events: tuple[EventDateGroup, ...] = ()
    articles: tuple[dict[str, Any], ...] = ()
    books: tuple[dict[str, Any], ...] = ()

    def __bool__(self) -> bool:
        return bool(self.events or self.articles or self.books)


def _title_key(title: str) -> str:
    return " ".join(title.split()).casefold()


_event_title_index_cache: tuple[Any, dict[str, str]] | None = None


def _event_paths_by_title(titles: Iterable[str]) -> list[str]:
    """The public paths of the published events with these titles.

    A wiki page's body names an event by its title only (the wiki source has no
    link for it), so the card is found by the title the event publishes.
    The title index is cached on the grouped events tuple identity (and memoized
    per request), so every card on a page shares one pass over the archive.
    """

    from core.request_cache import memoized

    wanted = [_title_key(title) for title in titles if title]
    if not wanted:
        return []

    def build() -> dict[str, str]:
        global _event_title_index_cache
        groups = event_groups()
        cached = _event_title_index_cache
        if cached is not None and cached[0] is groups:
            return cached[1]
        by_title: dict[str, str] = {}
        for event in (*groups.upcoming, *groups.recent):
            by_title.setdefault(_title_key(str(event.get("title", ""))), event["public_path"])
        _event_title_index_cache = (groups, by_title)
        return by_title

    by_title = memoized("content.topic_reading.event_paths_by_title", build)
    return [by_title[key] for key in wanted if key in by_title]


# An article body names a wiki topic or a docs page as a root-relative link,
# in Markdown (``](/wiki/data-engineer-roadmap)``) or in inline HTML
# (``href="/docs/courses/data-engineering-zoomcamp/"``), sometimes with the apex
# origin in front.  Blocks are matched as their JSON text, so a link inside a
# list item or a table cell counts the same as one in a paragraph.
_CITED_PATH = re.compile(
    r'(?:\]\(|href=\\?")(?:https://datatalks\.club)?(/(?:wiki|docs)/[^)"\s#?\\]+)'
)
_citations_cache: tuple[int, tuple[dict[str, Any], ...], dict[str, tuple[str, ...]]] | None = None


def _citations_index(records: tuple[dict[str, Any], ...]) -> dict[str, tuple[str, ...]]:
    global _citations_cache
    if _citations_cache is not None and _citations_cache[1] is records:
        return _citations_cache[2]
    index: dict[str, list[str]] = {}
    for record in records:
        path = record.get("public_path")
        if not path:
            continue
        if "cited_paths" in record and "blocks" not in record:
            cited_paths = record.get("cited_paths") or ()
            for cited in cited_paths:
                if isinstance(cited, str) and cited:
                    index.setdefault(cited.rstrip("/"), []).append(str(path))
            continue
        text = json.dumps(record.get("blocks") or (), ensure_ascii=False)
        for cited in dict.fromkeys(_CITED_PATH.findall(text)):
            index.setdefault(cited.rstrip("/"), []).append(str(path))
    frozen = {key: tuple(value) for key, value in index.items()}
    _citations_cache = (id(records), records, frozen)
    return frozen


def articles_citing(path: str) -> tuple[str, ...]:
    """The public paths of the articles whose body links to ``path``, newest first.

    A wiki topic or a docs page cannot carry a hand-written link back to every
    guide that builds on it (the wiki and docs sources live in their own
    repositories), so the reverse link is read from the articles themselves:
    the guide that links a topic is the guide the topic offers its reader.
    """

    return _citations_index(catalogue.articles()).get(path.split("#", 1)[0].rstrip("/"), ())


def citing_articles(path: str) -> tuple[dict[str, Any], ...]:
    """Resolve article backlinks without loading the other reading catalogues."""

    paths = dict.fromkeys(path.split("#", 1)[0] for path in articles_citing(path))
    if not paths:
        return ()
    records = _articles_by_path()
    return tuple(records[path] for path in paths if path in records)


_articles_by_path_cache: tuple[tuple[dict[str, Any], ...], dict[str, dict[str, Any]]] | None = None
_books_by_path_cache: tuple[tuple[dict[str, Any], ...], dict[str, dict[str, Any]]] | None = None


def _articles_by_path() -> dict[str, dict[str, Any]]:
    global _articles_by_path_cache
    records = catalogue.articles()
    if _articles_by_path_cache is not None and _articles_by_path_cache[0] is records:
        return _articles_by_path_cache[1]
    index = {record["public_path"]: record for record in records}
    _articles_by_path_cache = (records, index)
    return index


def _books_by_path() -> dict[str, dict[str, Any]]:
    global _books_by_path_cache
    records = catalogue.books()
    if _books_by_path_cache is not None and _books_by_path_cache[0] is records:
        return _books_by_path_cache[1]
    index: dict[str, dict[str, Any]] = {}
    for record in records:
        index[record["public_path"]] = record
        # A body written before books moved to dateless addresses still names
        # the dated spelling, which is the book's source slug.
        index.setdefault(f"/books/{record['slug']}.html", record)
    _books_by_path_cache = (records, index)
    return index


def topic_reading(paths: Iterable[str], *, event_titles: Iterable[str] = ()) -> TopicReading:
    """Sort public paths (and event titles) into the published events, articles
    and books they name."""

    wanted = list(dict.fromkeys(path.split("#", 1)[0] for path in paths if path))
    wanted.extend(path for path in _event_paths_by_title(event_titles) if path not in wanted)
    if not wanted:
        return TopicReading()
    articles_by_path = _articles_by_path()
    books_by_path = _books_by_path()
    articles = tuple(articles_by_path[path] for path in wanted if path in articles_by_path)
    books = {
        books_by_path[path]["public_path"]: books_by_path[path]
        for path in wanted
        if path in books_by_path
    }
    return TopicReading(
        events=event_timeline_groups(path for path in wanted if path.startswith("/events/")),
        articles=articles,
        books=tuple(books.values()),
    )
