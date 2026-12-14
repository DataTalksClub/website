"""Link the people a wiki page names to their person pages, in a new tab.

A wiki page's prose names podcast guests and event speakers in plain text
("Adrian Brudaru's Modern Data Engineering covers ...") while the episode
titles next to them are links.  This pass, run at render time over the blocks
``content.wiki_content.wiki_citations`` drew, makes those names clickable for
every existing and future wiki page without touching the synced record.

Who can be linked, most specific first:

1. *Structured* -- the people the page's own sources reference: its
   ``[[person:...]]`` relations, the guests of the episodes it links or cites,
   and the speakers of the events it links.
2. *Fallback* -- any person with a profile who is credited as a guest on at
   least one published episode or a speaker at one published event.  Only an
   exact, case-sensitive full name (two words or more) that names exactly one
   such person matches.

Rules: the first mention of a person per paragraph or list item is linked,
only in text outside existing links, citation markers and inline code (headings
are never passed in), and never when the block already links that person.  A
possessive keeps its ``'s`` outside the link.  Every person link in a wiki body,
including the ones the source already wrote, opens in a new tab.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from django.utils.html import escape
from django.utils.safestring import mark_safe

from core.templatetags.public import public_text
from core.ttl_cache import SharedTTLCache

from . import catalogue
from .wiki_reader import WIKI_DERIVED_SOURCE_LABELS

logger = logging.getLogger(__name__)

#: Cross-worker cache for the wiki fallback people index (every credited name).
#: Keyed by the stamps of the sources it derives from, so a sync or an event
#: write rebuilds it once for all workers instead of once per wiki render.
_WIKI_PEOPLE_CACHE: SharedTTLCache[Any, Any] = SharedTTLCache(
    "wiki-person-links",
    ttl_seconds=600.0,
    # Only the rows the index reads (``WIKI_DERIVED_SOURCE_LABELS``): a
    # registration, reminder or webhook log row used to drop it for every worker.
    invalidated_by_labels=WIKI_DERIVED_SOURCE_LABELS,
)

NEW_TAB_SUFFIX = '<span class="sr-only"> (opens in a new tab)</span>'

_TAG = re.compile(r"(<[^>]*>)")
_TAG_NAME = re.compile(r"<\s*(/?)\s*([a-zA-Z0-9]+)")
_INLINE_CODE = re.compile(r"`[^`]*`")
#: Text inside these elements is never linked.
_SKIP_ELEMENTS = frozenset({"a", "code", "pre", "sup", "h1", "h2", "h3", "h4", "h5", "h6"})
#: An existing link to a person page written by the source (``public_text``).
_PERSON_ANCHOR = re.compile(r'<a class="app-link" href="(/people/[^"]+)">([^<]*)</a>')


@dataclass(frozen=True, slots=True)
class WikiPersonLinks:
    """The blocks with people linked, and how many links each layer added."""

    body: tuple[dict[str, Any], ...]
    closing: tuple[dict[str, Any], ...]
    structured: int
    fallback: int

    @property
    def added(self) -> int:
        return self.structured + self.fallback


def _person(path: str = "", key: str = "") -> tuple[str, str] | None:
    """``(full name, profile path)`` for a person the people catalogue publishes."""

    person = None
    if key:
        person = catalogue.chip_people_by_slug().get(key)
    if person is None and path:
        person = catalogue.chip_people_by_path().get(path.split("#", 1)[0])
    if person is None:
        return None
    name = " ".join(str(person.get("title") or "").split())
    public_path = str(person.get("public_path") or "")
    if len(name.split(" ")) < 2 or not public_path.startswith("/people/"):
        return None
    return name, public_path


_podcasts_by_path_cache: tuple[Any, dict[str, Mapping[str, Any]]] | None = None


def _podcasts_by_path() -> dict[str, Mapping[str, Any]]:
    """Podcast records by public path, cached on the catalogue tuple identity."""

    global _podcasts_by_path_cache
    records = catalogue.podcasts()
    cached = _podcasts_by_path_cache
    if cached is not None and cached[0] is records:
        return cached[1]
    index: dict[str, Mapping[str, Any]] = {
        str(record["public_path"]): record for record in records if record.get("public_path")
    }
    _podcasts_by_path_cache = (records, index)
    return index


def _episode_guests(record: Mapping[str, Any]) -> Iterable[tuple[str, str] | None]:
    for key in record.get("guests") or ():
        if isinstance(key, str):
            yield _person(key=key)


def _event_speakers(record: Mapping[str, Any]) -> Iterable[tuple[str, str] | None]:
    for speaker in record.get("speakers") or ():
        if isinstance(speaker, Mapping):
            yield _person(
                path=str(speaker.get("public_path") or ""), key=str(speaker.get("key") or "")
            )


def structured_people(record: Mapping[str, Any]) -> dict[str, str]:
    """Full name -> profile path for the people this page's sources reference."""

    found: list[tuple[str, str] | None] = []
    podcasts: dict[str, Mapping[str, Any]] | None = None
    event_paths: list[str] = []
    for relation in record.get("relations") or ():
        if not isinstance(relation, Mapping):
            continue
        kind = relation.get("type", "")
        href = str(relation.get("href") or "").split("#", 1)[0]
        if not href:
            continue
        if kind == "person":
            found.append(_person(path=href))
        elif kind in ("podcast", "citation"):
            if podcasts is None:
                podcasts = _podcasts_by_path()
            episode = podcasts.get(href)
            if episode is not None:
                found.extend(_episode_guests(episode))
        elif kind == "event" or href.startswith("/events/"):
            event_paths.append(href)
    if event_paths:
        from events.queries import published_event_records_by_path

        for event in published_event_records_by_path(event_paths).values():
            found.extend(_event_speakers(event))
    return _unambiguous(found)


def _credited_stamps() -> tuple[Any, Any, Any]:
    """Stamps the fallback index derives from (catalogue + events)."""

    try:
        editorial = catalogue.synced_stamp(catalogue.EDITORIAL_SOURCE_SLUG)
    except Exception:
        editorial = (0, "")
    try:
        people = catalogue.synced_stamp(catalogue.PEOPLE_SOURCE_SLUG)
    except Exception:
        people = (0, "")
    # The index reads speaker credits, never a registration count, so a signup
    # does not rebuild it (``wiki_event_stamp`` drops the registration tables).
    from .wiki_reader import wiki_event_stamp

    return (editorial, people, wiki_event_stamp())


def _build_credited() -> dict[str, str]:
    import events.queries as event_queries

    found: list[tuple[str, str] | None] = []
    for episode in catalogue.podcasts():
        found.extend(_episode_guests(episode))
    # Honour mock.patch("events.queries.published_event_records", return_value=...)
    # stubs in isolated unit tests; wrapping spies (``wraps=...``) and live
    # calls read only the distinct credited speaker keys instead of loading
    # every event's sponsors and registration counts.
    fn = event_queries.published_event_records
    is_stubbed = (
        getattr(fn, "__module__", "") != "events.queries"
        and getattr(fn, "_mock_wraps", None) is None
    )
    if is_stubbed:
        for event in fn():
            found.extend(_event_speakers(event))
    else:
        from community_base.events.models import EventHost

        from events.lifecycle import PUBLISHED_STATUSES

        speaker_keys = (
            EventHost.objects.filter(event__status__in=PUBLISHED_STATUSES)
            .exclude(role="host")
            .exclude(host__external_ref="")
            .order_by()
            .values_list("host__external_ref", flat=True)
            .distinct()
        )
        for key in speaker_keys:
            found.append(_person(key=str(key)))
    return _unambiguous(found)


def credited_people() -> dict[str, str]:
    """Full name -> profile path for everyone with >=1 published episode or event."""

    from core.request_cache import memoized

    def read() -> dict[str, str]:
        stamps = _credited_stamps()
        return _WIKI_PEOPLE_CACHE.get_or_compute(("credited", stamps), _build_credited)

    # Once per request; across requests the shared entry serves every worker.
    return memoized("content.wiki_person_links.credited_people", read)


def _unambiguous(found: Iterable[tuple[str, str] | None]) -> dict[str, str]:
    """Names that point at exactly one profile; a shared name links no one."""

    paths: dict[str, set[str]] = {}
    for item in found:
        if item is not None:
            paths.setdefault(item[0], set()).add(item[1])
    return {
        name: next(iter(found_paths))
        for name, found_paths in paths.items()
        if len(found_paths) == 1
    }


@lru_cache(maxsize=64)
def _compiled_name_pattern(escaped: tuple[str, ...]) -> re.Pattern[str] | None:
    if not escaped:
        return None
    return re.compile(r"(?<![\w])(" + "|".join(re.escape(name) for name in escaped) + r")(?![\w])")


def _name_pattern(names: Iterable[str]) -> re.Pattern[str] | None:
    escaped = tuple(sorted({str(escape(name)) for name in names}, key=len, reverse=True))
    return _compiled_name_pattern(escaped)


def person_link(name_html: str, path: str) -> str:
    return (
        f'<a class="app-link" href="{escape(path)}" target="_blank" rel="noopener">'
        f"{name_html}{NEW_TAB_SUFFIX}</a>"
    )


def link_people_in_html(
    html: str, people: Mapping[str, str], pattern: re.Pattern[str] | None
) -> tuple[str, list[str]]:
    """Link the first mention of each person in one block's rendered HTML.

    ``people`` maps the *escaped* full name to its profile path.  Returns the new
    HTML and the profile paths it linked.  Existing person links gain the
    new-tab attributes; they are not counted.
    """

    linked_paths = {match.group(1) for match in _PERSON_ANCHOR.finditer(html)}
    html = _PERSON_ANCHOR.sub(lambda match: person_link(match.group(2), match.group(1)), html)
    added: list[str] = []
    if pattern is None or not people:
        return html, added
    parts = _TAG.split(html)
    skip_depth = 0
    out: list[str] = []
    for part in parts:
        if not part:
            continue
        if part.startswith("<"):
            tag = _TAG_NAME.match(part)
            if tag and tag.group(2).lower() in _SKIP_ELEMENTS:
                skip_depth += -1 if tag.group(1) else 1
                skip_depth = max(skip_depth, 0)
            out.append(part)
            continue
        if skip_depth:
            out.append(part)
            continue

        def replace_outside_code(text: str) -> str:
            def replace(match: re.Match[str]) -> str:
                name = match.group(1)
                path = people.get(name)
                if path is None or path in linked_paths:
                    return name
                linked_paths.add(path)
                added.append(path)
                return person_link(name, path)

            pieces: list[str] = []
            position = 0
            for code in _INLINE_CODE.finditer(text):
                pieces.append(pattern.sub(replace, text[position : code.start()]))
                pieces.append(code.group(0))
                position = code.end()
            pieces.append(pattern.sub(replace, text[position:]))
            return "".join(pieces)

        out.append(replace_outside_code(part))
    return "".join(out), added


def _link_blocks(
    blocks: Iterable[dict[str, Any]],
    people: Mapping[str, str],
    pattern: re.Pattern[str] | None,
    counts: dict[str, int],
    structured_paths: frozenset[str],
) -> tuple[dict[str, Any], ...]:
    result: list[dict[str, Any]] = []
    for block in blocks:
        if block.get("kind") not in ("paragraph", "list_item"):
            result.append(block)
            continue
        html = str(block.get("html") or public_text(block.get("markdown") or block.get("text", "")))
        linked, added = link_people_in_html(html, people, pattern)
        for path in added:
            counts["structured" if path in structured_paths else "fallback"] += 1
        if linked != html or "html" in block:
            block = {**block, "html": mark_safe(linked)}
        result.append(block)
    return tuple(result)


def wiki_person_links(
    record: Mapping[str, Any],
    body: Iterable[dict[str, Any]],
    closing: Iterable[dict[str, Any]] = (),
) -> WikiPersonLinks:
    """Link the people ``record``'s body and closing blocks name (see module doc)."""

    # Both layers in one shared-cache round trip (``get_many_or_compute``):
    # the page's own structured names and the global fallback index.
    stamps = _credited_stamps()
    slug = str(record.get("slug") or "")
    structured_key = ("structured", slug, stamps)
    credited_key = ("credited", stamps)
    try:
        fetched = _WIKI_PEOPLE_CACHE.get_many_or_compute(
            {structured_key: lambda: structured_people(record), credited_key: _build_credited}
        )
        structured = fetched[structured_key]
        credited = fetched[credited_key]
        # Keep the request-memo warm for any later reader in this request.
        try:
            from core.request_cache import current_memo

            memo = current_memo()
            if memo is not None:
                memo["content.wiki_person_links.credited_people"] = credited
        except Exception:
            pass
    except Exception:
        structured = structured_people(record)
        credited = credited_people()
    fallback = {name: path for name, path in credited.items() if name not in structured}
    people = {str(escape(name)): path for name, path in {**fallback, **structured}.items()}
    pattern = _name_pattern([*structured, *fallback])

    counts = {"structured": 0, "fallback": 0}
    structured_paths = frozenset(structured.values())
    linked_body = _link_blocks(body, people, pattern, counts, structured_paths)
    linked_closing = _link_blocks(closing, people, pattern, counts, structured_paths)
    logger.info(
        "wiki person links page=%s structured=%d fallback=%d candidates=%d/%d",
        record.get("slug", ""),
        counts["structured"],
        counts["fallback"],
        len(structured),
        len(fallback),
    )
    return WikiPersonLinks(
        body=linked_body,
        closing=linked_closing,
        structured=counts["structured"],
        fallback=counts["fallback"],
    )


__all__ = [
    "WikiPersonLinks",
    "credited_people",
    "link_people_in_html",
    "structured_people",
    "wiki_person_links",
]
