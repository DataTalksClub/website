"""Presentation helpers for the source-backed public documentation.

The docs read model owns content, URLs, and hierarchy.  This module only derives
bounded navigation and visual groups from that source data so the templates do
not have to render the complete 105-page tree on every route.
"""

from __future__ import annotations

import html
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from django.core.exceptions import ImproperlyConfigured

from core.ttl_cache import MonotonicTTLCache

from .docs_reader import (
    DocsNavigationItem,
    DocsNavigationTree,
    docs_breadcrumbs,
    docs_navigation_tree,
    docs_pages,
    docs_sync_stamp,
)

#: The course-family drawings the hub cards show, keyed by course title. The
#: hub used to rebuild the whole course catalogue on every render -- correlated
#: count subqueries over cohorts plus a project-count pass -- for a map of at
#: most a dozen entries. The map is request-memoized and held process-locally
#: for a minute; a course write clears it at once through the model-write
#: registry, so a renamed course never keeps its old drawing past the publish.
_SLUGS_CACHE: MonotonicTTLCache[str, dict[str, str]] = MonotonicTTLCache(
    ttl_seconds=60.0,
    invalidated_by_apps=frozenset({"courses"}),
)

_PRIMARY_HEADING = re.compile(
    r'^\s*<h1 id="(?P<id>[^"]+)">(?P<label>.*?)</h1>\s*',
    re.DOTALL,
)
_FIRST_PARAGRAPH = re.compile(r"<p>(?P<text>.*?)</p>", re.DOTALL)
_WHITESPACE = re.compile(r"\s+")
_DEFAULT_META_DESCRIPTION = "DataTalks.Club documentation."
_META_DESCRIPTION_MAX_LENGTH = 160
_MODULES_HEADING = re.compile(
    r'<h2 id="modules">(?P<label>.*?)</h2>\s*',
    re.DOTALL,
)
_NEXT_SECONDARY_HEADING = re.compile(r"<h2\b", re.DOTALL)
_CURRICULUM_ITEM = re.compile(
    r"\s*<p>(?P<title>.*?)</p>\s*(?P<details><ul>.*?</ul>)\s*",
    re.DOTALL,
)
_CURRICULUM_LINK = re.compile(
    r'^\s*<a\s+href="(?P<href>[^"]+)"(?:\s+[^>]*)?>(?P<label>.*?)</a>\s*$',
    re.DOTALL,
)
_TAGS = re.compile(r"<[^>]+>")
_MODULE_NUMBER = re.compile(r"\bModule\s+(?P<number>[0-9]+)\b", re.IGNORECASE)
_SENTENCE = re.compile(r"(?<=[.!?])\s+")
_TITLE_WORD = re.compile(r"[a-z0-9]+")
_HAS_ANCHOR = re.compile(r"<a\b", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class DocsCurriculumItem:
    """One source-authored module, workshop, or project in curriculum order."""

    marker: str
    title_text: str
    title_html: str
    details_html: str
    destination: str | None


@dataclass(frozen=True, slots=True)
class DocsCurriculum:
    """The source curriculum split around its ordered module sequence."""

    intro_html: str
    modules_heading_html: str
    items: tuple[DocsCurriculumItem, ...]
    remainder_html: str


@lru_cache(maxsize=128)
def docs_body_without_primary_heading(rendered: str) -> tuple[str, str]:
    """Move the source H1 into the shared cream page header.

    The visible title and its source heading anchor are preserved.  Returning
    the rendered body separately lets the ordinary content-page shell own the
    page hierarchy without duplicating the title.
    """

    match = _PRIMARY_HEADING.match(rendered)
    if match is None:
        return "", rendered
    return match.group("id"), rendered[match.end() :]


def docs_meta_description(document: Mapping[str, Any], rendered_body: str) -> str:
    """Return a page's meta description, derived from its own real content.

    A source ``description`` is used verbatim when the page has one. Most pages
    do not (88 of 106 at the time this was written), and publishing the same
    fallback sentence on all of them is a duplicate-content signal, not a
    per-page description. This derives one from the page's own first rendered
    paragraph -- presentation of the synced body, not hand-authored copy -- so
    every docs page keeps a real, page-specific summary.
    """

    existing = str(document.get("description") or "").strip()
    if existing:
        return existing
    return _body_description(rendered_body)


@lru_cache(maxsize=128)
def _body_description(rendered_body: str) -> str:
    match = _FIRST_PARAGRAPH.search(rendered_body)
    if match is None:
        return _DEFAULT_META_DESCRIPTION
    text = _WHITESPACE.sub(" ", html.unescape(_TAGS.sub("", match.group("text")))).strip()
    if not text:
        return _DEFAULT_META_DESCRIPTION
    if len(text) <= _META_DESCRIPTION_MAX_LENGTH:
        return text
    truncated = text[:_META_DESCRIPTION_MAX_LENGTH].rsplit(" ", 1)[0].rstrip(" ,;:—-")
    return f"{truncated}…" if truncated else text[:_META_DESCRIPTION_MAX_LENGTH]


def docs_meta_title(document: Mapping[str, Any]) -> str:
    """Build a docs page's ``<title>`` from its place in the tree, not its name alone.

    Six pages are titled "Prerequisites", six "Getting Started", six
    "Curriculum" and so on -- one per course family -- so the page's own title
    is not enough to make the ``<title>`` unique. Folding in the immediate
    parent from ``docs_breadcrumbs`` (e.g. "Prerequisites · Data Engineering
    Zoomcamp") disambiguates every one of them. Top-level pages (Documentation,
    Courses, General, Activities, each course's own index) have no ambiguity to
    resolve, so they keep the plain form.
    """

    title = str(document["title"])
    breadcrumbs = docs_breadcrumbs(document)
    if len(breadcrumbs) <= 1:
        return f"{title} — DataTalks.Club Documentation"
    parent_title = str(breadcrumbs[-1]["title"])
    return f"{title} · {parent_title} — DataTalks.Club Docs"


@lru_cache(maxsize=128)
def docs_curriculum(rendered_body: str) -> DocsCurriculum | None:
    """Derive an ordered learning flow from the source's Modules section.

    Curriculum documents use a stable Markdown shape: a Modules H2 followed by
    title paragraphs and their bullet lists.  If a future source page differs,
    this helper returns ``None`` and the template renders the complete prose
    unchanged rather than dropping or guessing content.
    """

    heading = _MODULES_HEADING.search(rendered_body)
    if heading is None:
        return None
    next_heading = _NEXT_SECONDARY_HEADING.search(rendered_body, heading.end())
    items_end = next_heading.start() if next_heading is not None else len(rendered_body)
    items_html = rendered_body[heading.end() : items_end]
    matches = tuple(_CURRICULUM_ITEM.finditer(items_html))
    if not matches:
        return None

    cursor = 0
    items: list[DocsCurriculumItem] = []
    for position, match in enumerate(matches, start=1):
        if items_html[cursor : match.start()].strip():
            return None
        title_html = match.group("title")
        destination = None
        link = _CURRICULUM_LINK.fullmatch(title_html)
        if link is not None:
            destination = html.unescape(link.group("href"))
            title_html = link.group("label")
        details_html = match.group("details")
        if destination is not None and _HAS_ANCHOR.search(details_html):
            # The template wraps a card with a ``destination`` in a single outer
            # ``<a>``. A details list that itself links out (for example the
            # Final Project module pointing readers to its own project page)
            # would then nest an ``<a>`` inside that ``<a>``, which is invalid
            # HTML: a browser reparents the inner link and visually splits one
            # module into several boxes. Render this item as a static card
            # instead so the inline links inside its details keep working.
            destination = None
        title_text = html.unescape(_TAGS.sub("", title_html)).strip()
        number = _MODULE_NUMBER.search(title_text)
        if number is not None:
            marker = number.group("number").zfill(2)
        elif "workshop" in title_text.casefold():
            marker = "Workshop"
        elif "project" in title_text.casefold():
            marker = "Project"
        else:
            marker = str(position).zfill(2)
        items.append(
            DocsCurriculumItem(
                marker=marker,
                title_text=title_text,
                title_html=title_html,
                details_html=details_html,
                destination=destination,
            )
        )
        cursor = match.end()
    if items_html[cursor:].strip():
        return None

    return DocsCurriculum(
        intro_html=rendered_body[: heading.start()],
        modules_heading_html=heading.group("label"),
        items=tuple(items),
        remainder_html=rendered_body[items_end:],
    )


@dataclass(frozen=True, slots=True)
class DocsRailUnit:
    """One row of the guide rail, and the group it opens when the reader is in it."""

    item: DocsNavigationItem
    is_current: bool
    is_open: bool
    children: tuple[DocsRailUnit, ...]


@dataclass(frozen=True, slots=True)
class DocsRail:
    """The pages of the guide the reader is inside, with their place in it marked."""

    root: DocsNavigationItem
    units: tuple[DocsRailUnit, ...]
    page_count: int
    root_is_current: bool


def docs_ancestry(
    tree: DocsNavigationTree,
    public_path: str,
) -> tuple[DocsNavigationItem, ...]:
    """Return the path from the documentation root down to one page, inclusive."""

    chain: list[DocsNavigationItem] = []
    current = tree.by_path.get(public_path)
    while current is not None:
        chain.append(current)
        if current.public_path == tree.root.public_path:
            break
        parent_path = current.page.get("parent_path")
        current = tree.by_path.get(str(parent_path)) if parent_path else tree.root
    return tuple(reversed(chain))


def docs_guide_root(
    tree: DocsNavigationTree,
    public_path: str,
) -> DocsNavigationItem | None:
    """Return the guide a page belongs to: the unit its rail is a list of.

    Under Courses the guide is the course family, Zoomcamp Logistics, or the
    Course Management Platform -- the second level, where a reader's "where am I"
    question is actually answered.  Under General and Activities, which are one
    level shallower, it is the area itself.  A second-level page with no children
    of its own (Course FAQ) falls back to its area, so its rail lists the pages it
    is genuinely among instead of standing empty.

    This replaces a walk to the immediate parent, which on a Zoomcamp Logistics
    leaf showed the five pages of Communication and no trace of the guide those
    five sit in: the reader could see their section and not the other four.
    """

    levels = [item for item in docs_ancestry(tree, public_path) if item is not tree.root]
    if not levels:
        return None
    if levels[0].public_path in {"/docs/general/", "/docs/activities/"}:
        return levels[0]
    candidates = [item for item in levels[:2] if item.children]
    if candidates:
        return candidates[-1]
    return levels[0]


def _rail_unit(
    item: DocsNavigationItem,
    public_path: str,
    ancestry: frozenset[str],
    *,
    nested: bool,
) -> DocsRailUnit:
    is_current = item.public_path == public_path
    # One level of nesting, and only under the group the reader is in: the rail
    # shows a guide, never the whole 105-page tree.
    is_open = not nested and item.public_path in ancestry and bool(item.children)
    return DocsRailUnit(
        item=item,
        is_current=is_current,
        is_open=is_open,
        children=tuple(
            _rail_unit(child, public_path, ancestry, nested=True) for child in item.children
        )
        if is_open
        else (),
    )


def docs_rail(tree: DocsNavigationTree, public_path: str) -> DocsRail | None:
    """Build the sibling navigation one documentation page shows beside its body."""

    root = docs_guide_root(tree, public_path)
    if root is None or not root.children:
        return None
    ancestry = frozenset(item.public_path for item in docs_ancestry(tree, public_path))
    return DocsRail(
        root=root,
        units=tuple(
            _rail_unit(child, public_path, ancestry, nested=False) for child in root.children
        ),
        page_count=docs_subtree_count(root),
        root_is_current=root.public_path == public_path,
    )


def _preorder(item: DocsNavigationItem) -> tuple[DocsNavigationItem, ...]:
    return (item, *(entry for child in item.children for entry in _preorder(child)))


def _guide_neighbors(
    order: tuple[DocsNavigationItem, ...], public_path: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """The pages before and after one page in an explicit reading order."""

    paths = [item.public_path for item in order]
    if public_path not in paths:
        return None, None
    index = paths.index(public_path)
    previous = dict(order[index - 1].page) if index else None
    following = dict(order[index + 1].page) if index + 1 < len(order) else None
    return previous, following


def docs_guide_sequence(
    tree: DocsNavigationTree,
    public_path: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return the previous and next page in the order the sidebar shows.

    The sequence is the guide itself, its pages, and the pages of the open
    group -- the same entries the rail draws -- so the row continues across a
    group boundary instead of dead-ending at the last page of a group, and so
    it never names a page the rail hides (owner, 2026-12-11: from Brand
    Assets, Previous read "Suspicious Job Postings", a nested child of the
    closed Jobs group, instead of "Jobs"). A page deeper than the rail's one
    open level keeps its depth-first neighbors, with the same titles.
    """

    rail = docs_rail(tree, public_path)
    if rail is None:
        return None, None
    order = [rail.root]
    for unit in rail.units:
        order.append(unit.item)
        if unit.is_open:
            order.extend(child.item for child in unit.children)
    if public_path not in {item.public_path for item in order}:
        root = docs_guide_root(tree, public_path)
        if root is None:
            return None, None
        return _guide_neighbors(_preorder(root), public_path)
    return _guide_neighbors(tuple(order), public_path)


@dataclass(frozen=True, slots=True)
class DocsSiblingPage:
    """The same page in another course family, named by the family it belongs to."""

    title: str
    public_path: str


def docs_sibling_family_pages(
    tree: DocsNavigationTree,
    public_path: str,
) -> tuple[DocsSiblingPage, ...]:
    """Return this page's counterpart in the other Zoomcamp guides.

    All six families publish the same page set -- Prerequisites, Getting Started,
    Curriculum, Environment Setup, Project, Resources -- so a reader on one
    course's Environment Setup is one link from the other five.  The relation is
    derived from titles the two guides already share; nothing is hand-listed.
    """

    families, _support = docs_home_course_groups(tree)
    current = tree.by_path.get(public_path)
    if current is None:
        return ()
    parent_path = str(current.page.get("parent_path") or "")
    family = next((item for item in families if item.public_path == parent_path), None)
    if family is None:
        return ()
    key = _title_key(current.title)
    return tuple(
        DocsSiblingPage(title=other.title, public_path=page.public_path)
        for other in families
        if other.public_path != family.public_path
        for page in other.children
        if _title_key(page.title) == key
    )


def docs_home_course_groups(
    tree: DocsNavigationTree,
) -> tuple[tuple[DocsNavigationItem, ...], tuple[DocsNavigationItem, ...]]:
    """Split the course guides the hub draws as cards from the shared support guides.

    A course guide declares itself a card in the docs repository (``hub_card:
    true`` on its index page). The rule used to be a title match on "Zoomcamp",
    which put the one course whose name does not end in it among the platform
    pages.
    """

    courses = tree.by_path.get("/docs/courses/")
    if courses is None:
        return (), ()
    families = tuple(item for item in courses.children if item.page.get("hub_card"))
    support = tuple(item for item in courses.children if item not in families)
    return families, support


def docs_home_areas(tree: DocsNavigationTree) -> tuple[DocsNavigationItem, ...]:
    """Return the source General and Activities groups in navigation order."""

    wanted = {"/docs/general/", "/docs/activities/"}
    return tuple(item for item in tree.root.children if item.public_path in wanted)


def docs_card_pages(
    family: DocsNavigationItem,
    listed: tuple[str, ...],
) -> tuple[DocsNavigationItem, ...]:
    """The pages one course card links to: the listed titles, in the listed order.

    ``listed`` is the ``hub_card_pages`` front matter of the Courses page, so every
    card shows the same pages in the same order and a guide's extras (Q&A, What's
    New, partner offers) stay inside the guide. A guide that lacks a listed page
    shows fewer links. With no list declared, a card shows all of its pages.
    """

    if not listed:
        return family.children
    by_title = {child.title: child for child in reversed(family.children)}
    return tuple(by_title[title] for title in listed if title in by_title)


@dataclass(frozen=True, slots=True)
class DocsGuideEntry:
    """One guide as the hub draws it: its own page, what it holds, its drawing."""

    item: DocsNavigationItem
    page_count: int
    family_slug: str
    sections: tuple[DocsGuideEntry, ...]
    card_pages: tuple[DocsNavigationItem, ...] = ()
    summary: str = ""

    @property
    def title(self) -> str:
        return self.item.title

    @property
    def description(self) -> str:
        return self.item.description

    @property
    def public_path(self) -> str:
        return self.item.public_path

    @property
    def pages(self) -> tuple[DocsNavigationItem, ...]:
        return self.item.children


@dataclass(frozen=True, slots=True)
class DocsStartCard:
    """One reader's first step, as the home page's "Start here" section writes it."""

    title: str
    body_html: str


@dataclass(frozen=True, slots=True)
class DocsHomeIntro:
    """The home page body split into the hero standfirst and the "Start here" row."""

    standfirst_html: str
    start_heading: str
    start_cards: tuple[DocsStartCard, ...]
    remainder_html: str


@dataclass(frozen=True, slots=True)
class DocsHub:
    """The hub's chapters, each derived from the source tree and its front matter.

    Course cards are the guides that declare ``hub_card``. A support guide whose
    children have children of their own (Zoomcamp Logistics) opens a chapter of
    its own, with one card per section that holds pages; a section with no pages
    of its own (Quick Lookup) is an index, which the "Start here" row links.
    General and Activities are two chapters, because they serve different
    readers: Slack rules for members, event formats for attendees and guests.
    """

    courses: DocsNavigationItem | None
    families: tuple[DocsGuideEntry, ...]
    sectioned: tuple[DocsGuideEntry, ...]
    community: tuple[DocsGuideEntry, ...]
    activities: tuple[DocsGuideEntry, ...]


def docs_subtree_count(item: DocsNavigationItem) -> int:
    """Count the documents under one navigation item, at any depth."""

    return sum(1 + docs_subtree_count(child) for child in item.children)


def _title_key(title: str) -> str:
    """A lenient join key between two corpora that name the same course.

    The docs call it "Stock Market Analytics Zoomcamp" and the course catalogue
    "Stock Markets Analytics Zoomcamp".  Comparing the titles word by word, with a
    plural word folded onto its singular, joins the two without either side
    hardcoding the other's spelling -- and without a slug map that would have to be
    edited every time a course is added.
    """

    words = _TITLE_WORD.findall(title.casefold())
    return " ".join(word[:-1] if len(word) > 3 and word.endswith("s") else word for word in words)


def _build_illustration_slugs() -> dict[str, str]:
    from core.home_content import course_catalog

    return {_title_key(course.title): course.family for course in course_catalog()}


def _illustration_slugs() -> dict[str, str]:
    """Map a course title to the family slug its drawing is filed under."""

    from core.request_cache import memoized

    return memoized(
        "content.docs_presentation.illustration_slugs",
        lambda: _SLUGS_CACHE.get_or_compute("slugs", _build_illustration_slugs),
    )


def _guide_entry(
    item: DocsNavigationItem,
    slugs: Mapping[str, str],
    *,
    listed: tuple[str, ...] = (),
) -> DocsGuideEntry:
    return DocsGuideEntry(
        item=item,
        page_count=docs_subtree_count(item),
        family_slug=slugs.get(_title_key(item.title), ""),
        sections=tuple(
            DocsGuideEntry(
                item=child,
                page_count=docs_subtree_count(child),
                family_slug="",
                sections=(),
            )
            for child in item.children
            if child.children
        ),
        card_pages=docs_card_pages(item, listed),
        summary=item.description or _page_summary(item),
    )


def _page_summary(item: DocsNavigationItem) -> str:
    """A row's one-line summary when its page has no ``description``: its first sentence."""

    match = _FIRST_PARAGRAPH.search(str(item.page.get("body_html") or ""))
    if match is None:
        return ""
    text = _collapse(html.unescape(_TAGS.sub("", match.group("text"))))
    return _SENTENCE.split(text, maxsplit=1)[0] if text else ""


def _area_rows(tree: DocsNavigationTree, path: str) -> tuple[DocsNavigationItem, ...]:
    area = tree.by_path.get(path)
    return area.children if area is not None else ()


@lru_cache(maxsize=4)
def _cached_hub(
    stamp: tuple[int, str],
    paths: tuple[str, ...],
    slugs_fingerprint: tuple[tuple[str, str], ...],
) -> DocsHub:
    """The hub chapters for the current tree, rebuilt at most once per state.

    The hub walks every page (counts, one-line summaries) and used to do it on
    every render -- ~25 ms on the small reference fixture, more on the real
    105-page corpus -- while the inputs only move when the docs stamp, the tree
    shape, or the course map moves. The key carries all three, so a sync, a
    hierarchy edit, or a course rename rebuilds instead of serving stale cards.
    """

    return _build_hub(docs_navigation_tree(), dict(slugs_fingerprint))


def _build_hub(tree: DocsNavigationTree, slugs: Mapping[str, str]) -> DocsHub:
    """Group documentation pages into the chapters the hub draws."""

    families, support = docs_home_course_groups(tree)
    courses = tree.by_path.get("/docs/courses/")
    listed = tuple(courses.page.get("hub_card_pages") or ()) if courses is not None else ()
    return DocsHub(
        courses=courses,
        families=tuple(_guide_entry(item, slugs, listed=listed) for item in families),
        sectioned=tuple(
            _guide_entry(item, slugs)
            for item in support
            if any(child.children for child in item.children)
        ),
        community=tuple(_guide_entry(row, slugs) for row in _area_rows(tree, "/docs/general/")),
        activities=tuple(_guide_entry(row, slugs) for row in _area_rows(tree, "/docs/activities/")),
    )


def docs_hub(tree: DocsNavigationTree) -> DocsHub:
    """Group every documentation page into the chapters the hub draws.

    The live tree's hub rides the stamp-keyed cache; a synthetic tree (tests
    exercising the grouping) builds directly, so the grouping stays a pure
    function of the tree it is handed.
    """

    try:
        current = docs_navigation_tree()
    except ImproperlyConfigured:
        return _build_hub(tree, _illustration_slugs())
    if current is not None and tree is current:
        slugs = _illustration_slugs()
        return _cached_hub(
            docs_sync_stamp(),
            tuple(item.public_path for item in tree.preorder),
            tuple(sorted(slugs.items())),
        )
    return _build_hub(tree, _illustration_slugs())


_START_HERE_HEADING = re.compile(
    r'<h2 id="[^"]*">(?P<label>Start here)</h2>\s*',
    re.DOTALL | re.IGNORECASE,
)
_START_CARD = re.compile(
    r'\s*<h3 id="[^"]*">(?P<title>.*?)</h3>\s*(?P<body>.*?)(?=<h[23]\b|\Z)',
    re.DOTALL,
)


@lru_cache(maxsize=128)
def docs_home_intro(rendered_body: str) -> DocsHomeIntro:
    """Split the home page body into the hero standfirst and the "Start here" cards.

    The hero carries the title, the source's first paragraph and search, nothing
    else. The source's "Start here" section -- an H2 with one H3 per reader and a
    short paragraph of links under each -- becomes the row of cards below the hero.
    If the source has no such section, everything after the standfirst stays in
    the hero as prose, so no source text is ever dropped.
    """

    first = _FIRST_PARAGRAPH.search(rendered_body)
    if first is None:
        return DocsHomeIntro("", "", (), rendered_body)
    standfirst = rendered_body[: first.end()]
    rest = rendered_body[first.end() :]
    heading = _START_HERE_HEADING.search(rest)
    if heading is None:
        return DocsHomeIntro(standfirst, "", (), rest)
    section_end = _NEXT_SECONDARY_HEADING.search(rest, heading.end())
    section = rest[heading.end() : section_end.start() if section_end else len(rest)]
    cards: list[DocsStartCard] = []
    cursor = 0
    for match in _START_CARD.finditer(section):
        if section[cursor : match.start()].strip():
            return DocsHomeIntro(standfirst, "", (), rest)
        cards.append(DocsStartCard(title=match.group("title"), body_html=match.group("body")))
        cursor = match.end()
    if not cards or section[cursor:].strip():
        return DocsHomeIntro(standfirst, "", (), rest)
    remainder = rest[: heading.start()] + (rest[section_end.start() :] if section_end else "")
    return DocsHomeIntro(standfirst, heading.group("label"), tuple(cards), remainder.strip())


@dataclass(frozen=True, slots=True)
class DocsSearchResult:
    """One documentation page matching a reader's search terms.

    Six pages are called "Project" and six "Curriculum", and 88 of the 106 pages
    carry no description at all, so a result row that is only a title tells the
    reader nothing about which of the six they are looking at.  The trail names
    the guide the page sits in, and the snippet is the page's own description or
    the first sentence that actually contains the term, with the term marked.
    """

    title: str
    description: str
    public_path: str
    trail: str
    title_html: str
    snippet_html: str


@dataclass(frozen=True, slots=True)
class _DocsSearchDocument:
    """A search corpus entry: the displayed page plus the fields matches rank by."""

    title: str
    description: str
    public_path: str
    trail: str
    body_text: str
    title_key: str
    description_key: str
    haystack: str


@lru_cache(maxsize=4)
def _docs_search_corpus(stamp: tuple[int, str]) -> tuple[_DocsSearchDocument, ...]:
    """Build the title/description/body search corpus of exactly one synced state.

    Wiki search reads a checked ``wiki_search.json`` built ahead of time from the wiki
    projection.  Docs has no such build step yet, so this derives the same shape
    directly from the rendered bodies the detail pages already produce.  The cache key
    is the synced state the corpus was built from: a sync changes the stamp, and the
    next search rebuilds the corpus instead of serving stale matches for the life of
    the process.
    """

    corpus: list[_DocsSearchDocument] = []
    for page in docs_pages():
        title = str(page["title"])
        description = str(page.get("description") or "")
        rendered = str(page.get("body_html") or "")
        body_text = _collapse(html.unescape(_TAGS.sub(" ", rendered)))
        trail = " / ".join(str(level["title"]) for level in docs_breadcrumbs(page)[1:])
        corpus.append(
            _DocsSearchDocument(
                title=title,
                description=description,
                public_path=str(page["public_path"]),
                trail=trail,
                body_text=body_text,
                title_key=title.casefold(),
                description_key=description.casefold(),
                haystack=" ".join((title, description, body_text)).casefold(),
            )
        )
    return tuple(corpus)


def _collapse(text: str) -> str:
    return " ".join(text.split())


def _mark_terms(text: str, terms: tuple[str, ...]) -> str:
    """Escape one line of source text and wrap each matched term in ``<mark>``.

    The marking happens on the plain text and the escaping on each fragment, so a
    term that looks like the middle of an entity ("amp", "lt") can never mark the
    escaping this function itself introduced.
    """

    if not text:
        return ""
    pattern = re.compile("|".join(re.escape(term) for term in terms), re.IGNORECASE)
    parts: list[str] = []
    cursor = 0
    for match in pattern.finditer(text):
        parts.append(html.escape(text[cursor : match.start()]))
        parts.append(f"<mark>{html.escape(match.group(0))}</mark>")
        cursor = match.end()
    parts.append(html.escape(text[cursor:]))
    return "".join(parts)


def _snippet(document: _DocsSearchDocument, terms: tuple[str, ...]) -> str:
    """The page's own description, or the first body sentence holding a term."""

    if document.description:
        return document.description
    for sentence in _SENTENCE.split(document.body_text):
        lowered = sentence.casefold()
        if any(term in lowered for term in terms):
            return _collapse(sentence)
    return ""


def docs_search_results(query: str) -> tuple[DocsSearchResult, ...]:
    """Return documentation pages matching every term, title matches first.

    Terms are ANDed and matched case-insensitively, as the wiki's own search does.
    Results used to come back in tree order and stopped at the first 100 found,
    which put the page literally titled *Certification* nineteenth for the query
    "certificate".  Ranking is where the match was found -- title, then
    description, then body -- and tree order breaks ties, so the whole corpus is
    ranked before the cap applies rather than the cap deciding what is ranked.
    """

    terms = tuple(query.casefold().split())
    if not terms:
        return ()
    stamp = docs_sync_stamp()
    if not stamp[0]:
        return ()
    ranked: list[tuple[int, int, DocsSearchResult]] = []
    for position, document in enumerate(_docs_search_corpus(stamp)):
        if not all(term in document.haystack for term in terms):
            continue
        if all(term in document.title_key for term in terms):
            rank = 0
        elif all(term in f"{document.title_key} {document.description_key}" for term in terms):
            rank = 1
        else:
            rank = 2
        ranked.append(
            (
                rank,
                position,
                DocsSearchResult(
                    title=document.title,
                    description=document.description,
                    public_path=document.public_path,
                    trail=document.trail,
                    title_html=_mark_terms(document.title, terms),
                    snippet_html=_mark_terms(_snippet(document, terms), terms),
                ),
            )
        )
    ranked.sort(key=lambda entry: (entry[0], entry[1]))
    return tuple(result for _rank, _position, result in ranked[:100])
