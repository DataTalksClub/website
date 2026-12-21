"""Composition for the public wiki surfaces (design system rebuild, issue #179).

The wiki pages read the same checked wiki data the rest of the site reads, and this
module is where that data becomes the shapes the templates draw: the neighbourhood
the graph page draws, its headline totals, and the graph's node groups.

``/wiki/graph`` answers one question — *what is connected to what* — so each node
group leads with the nodes the graph itself makes busiest, and keeps its complete
list folded behind them for the reader who wants the whole inventory.  The A-Z
catalogue of wiki pages belongs to ``/wiki`` and the pages filed by kind belong to
``/wiki/special-pages``; this page links to them rather than restating them.

Nothing here invents a fact.  A node type, a count or an edge the data does not
carry raises :class:`~django.core.exceptions.ImproperlyConfigured` instead of
rendering a plausible-looking placeholder, the same rule ``core.home_content``
follows for the homepage.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from math import log
from pathlib import Path
from typing import Any

from django.core.exceptions import ImproperlyConfigured

# The ring the homepage draws its wiki hub on.  The graph page draws a hub of its
# own, as the same single scalable SVG, so the geometry is imported rather than
# copied: one ring, one definition.
from core.graph_layout import (
    RING_SPOKES,
    WIDE_WRAP_OVER,
    GraphLayout,
    GraphPoint,
    ring_layouts,
)
from core.ttl_cache import TieredTTLCache

from . import catalogue
from .podcast_content import ordered_podcasts
from .podcast_routes import podcast_canonical_path
from .public_graph import safe_public_graph_url
from .wiki_reader import WIKI_DERIVED_SOURCE_LABELS, wiki_event_stamp

#: The wiki's default social-card image. It is a design asset that ships with
#: the app, not editorial content, so it stays a file; the route that serves it
#: still asks the published manifest before handing it over. The reviewed ingest
#: tree keeps its own copy because its digest covers it, and that copy is
#: evidence rather than something a request reads.
WIKI_ASSET_ROOT = Path(__file__).with_name("wiki_assets")

_PODCAST_GRAPH_PATH = re.compile(r"/podcast/s[0-9]{2,4}/e[0-9]{2,4}-[a-z0-9_][a-z0-9_.-]*")

# Every node type the graph carries, in the order /wiki/graph presents them: the
# heading, the one-line description of what that group is, and the page that
# already indexes that kind of thing in full (the graph page sends a reader
# there instead of being a second index).  A type outside this table is a data
# change the page must not silently swallow.
GRAPH_GROUPS: tuple[tuple[str, str, str, tuple[str, str] | None], ...] = (
    (
        "wiki",
        "Wiki topics",
        "Topic pages written by the community.",
        ("wiki-home", "browse every wiki page A–Z"),
    ),
    (
        "article",
        "Guides, comparisons and roadmaps",
        "The typed wiki pages: guides, comparisons, roadmaps, transitions and how-tos.",
        ("wiki-special", "browse the pages filed by kind"),
    ),
    ("topic", "Keywords", "Keywords the wiki indexes across its pages.", None),
    (
        "podcast",
        "Podcast episodes",
        "Episodes the wiki pages cite.",
        ("podcast", "browse every podcast episode"),
    ),
    ("person", "People", "Guests, hosts and authors the wiki pages link to.", None),
    ("book", "Books", "Books the wiki pages cite.", ("books", "browse every book")),
)

# The two totals the graph page leads with, and the key each one reads.
GRAPH_TOTALS: tuple[tuple[str, str], ...] = (
    ("nodes", "pages, people and keywords"),
    ("links", "connections between them"),
)

# How many nodes of a type the page shows before folding the rest away.  Twelve
# is a couple of rows of pills: enough to be a way in, few enough to read.
GROUP_ENTRY_POINTS = 12

# The graph page draws the wiki page with the most connections to other wiki
# pages, and draws this many of them: the ring the drawing is laid out on.
NEIGHBOURHOOD_SPOKES = RING_SPOKES


@dataclass(frozen=True, slots=True)
class GraphBrowse:
    """The page that indexes one node type in full, and how the graph names it."""

    url_name: str
    label: str


@dataclass(frozen=True, slots=True)
class GraphGroup:
    """One node type of the graph: its busiest nodes first, then all the rest.

    The group still carries every node the data has for the type — nothing is
    dropped and every node keeps the identifier the graph gives it — but the
    page shows the ways in and folds the remainder away, because a band of a
    thousand pills is an inventory rather than something a reader can explore.
    """

    key: str
    title: str
    description: str
    browse: GraphBrowse | None
    entries: tuple[dict[str, Any], ...]
    rest: tuple[dict[str, Any], ...]

    @property
    def nodes(self) -> tuple[dict[str, Any], ...]:
        return self.entries + self.rest

    @property
    def count(self) -> int:
        return len(self.entries) + len(self.rest)

    @property
    def rest_count(self) -> int:
        return len(self.rest)

    @property
    def heading_id(self) -> str:
        return f"graph-{self.key}-heading"


@dataclass(frozen=True, slots=True)
class GraphTotal:
    """One headline number of the graph, formatted the way the design writes it."""

    value: str
    label: str


@dataclass(frozen=True, slots=True)
class GraphNeighbourhood:
    """The drawn hub, the neighbours drawn around it, and how many it really has.

    ``layouts`` is the same drawing arranged for a wide and for a narrow screen;
    the page renders both as one scalable SVG each and shows one at a time.
    """

    title: str
    url: str
    spokes: tuple[GraphPoint, ...]
    connections: int
    layouts: tuple[GraphLayout, ...]


@dataclass(frozen=True, slots=True)
class EpisodeGraphNeighbour:
    """One deduplicated, directly incident node for a podcast episode.

    The graph can carry more than one record for the same pair of nodes.  The
    episode surface keeps that graph fact in the contract: ``weight`` is the
    deterministic aggregate, ``raw_links`` records how many source records
    contributed, and ``relation_kinds`` retains every relation kind rather than
    selecting one at render time.
    """

    id: str
    label: str
    title: str
    type: str
    url: str
    relation_kinds: tuple[str, ...]
    weight: int
    raw_links: int

    @property
    def relation_kind(self) -> str:
        """The stable human-readable form of one or more graph relations."""

        return ", ".join(self.relation_kinds)

    @property
    def kind(self) -> str:
        """Compatibility name for callers that use the graph link field name."""

        return self.relation_kind


@dataclass(frozen=True, slots=True)
class EpisodeGraph:
    """The graph contract exposed to a podcast template.

    ``neighbors`` is every directly linked node, strongest first; the page
    turns it into reader terms through :func:`episode_connections`.
    """

    state: str
    title: str
    url: str
    hub_id: str
    neighbors: tuple[EpisodeGraphNeighbour, ...]
    raw_links: int
    unique_neighbors: int

    @property
    def available(self) -> bool:
        return self.state == "available"

    @property
    def neighbours(self) -> tuple[EpisodeGraphNeighbour, ...]:
        """British spelling for Python callers; templates use ``neighbors``."""

        return self.neighbors


def _hierarchical_podcast_graph_path(record: dict[str, Any]) -> str:
    """Build the graph-only destination for one validated podcast record.

    The route owner supplies the stable episode identifier format.  The graph
    still has to translate the older node URLs its records were built with, so a
    graph link never reintroduces the retired flat ``.html`` spelling.
    """

    slug = record.get("slug")
    season = record.get("season")
    episode = record.get("episode")
    if (
        not isinstance(slug, str)
        or re.fullmatch(r"[a-z0-9_][a-z0-9_.-]*", slug) is None
        or isinstance(season, bool)
        or not isinstance(season, int)
        or season < 1
        or isinstance(episode, bool)
        or not isinstance(episode, int)
        or episode < 1
    ):
        return ""
    return safe_public_graph_url(podcast_canonical_path(season=season, episode=episode, slug=slug))


def _podcast_graph_url(node: dict[str, str], *, podcast_records: dict[str, Any]) -> str:
    """Return only a hierarchical, known podcast destination for a graph node."""

    slug = node["id"].removeprefix("podcast:")
    record = podcast_records.get(slug)
    if not isinstance(record, dict):
        # A few checked graph IDs normalize source slugs (for example by
        # dropping a leading underscore or a filename suffix).  The checked
        # source URL remains the unambiguous identity in that case; use it only
        # to find the catalogue record, then emit the rebuilt route below.
        source_url = node["source_url"]
        record = next(
            (
                candidate
                for candidate in podcast_records.values()
                if isinstance(candidate, dict) and candidate.get("public_path") == source_url
            ),
            None,
        )
    if isinstance(record, dict):
        return _hierarchical_podcast_graph_path(record)
    # A pure graph fixture may not carry the catalogue index.  Preserve an
    # already hierarchical source URL, but never pass an old flat URL through.
    return node["url"] if _PODCAST_GRAPH_PATH.fullmatch(node["url"]) else ""


def _episode_graph_nodes(
    graph: dict[str, Any], *, podcast_records: dict[str, Any]
) -> dict[str, dict[str, str]]:
    raw_nodes = graph.get("nodes")
    if not isinstance(raw_nodes, (list, tuple)):
        raise ImproperlyConfigured("The wiki graph node collection is invalid.")
    nodes: dict[str, dict[str, str]] = {}
    for raw_node in raw_nodes:
        if not isinstance(raw_node, dict):
            raise ImproperlyConfigured("The wiki graph contains a malformed node.")
        node_id = raw_node.get("id")
        node_title = raw_node.get("title")
        node_label = raw_node.get("label", node_title)
        node_type = raw_node.get("type")
        if (
            not isinstance(node_id, str)
            or not node_id
            or node_id in nodes
            or not isinstance(node_title, str)
            or not node_title
            or not isinstance(node_label, str)
            or not node_label
            or not isinstance(node_type, str)
            or not node_type
        ):
            raise ImproperlyConfigured("The wiki graph contains an invalid node contract.")
        source_url = safe_public_graph_url(raw_node.get("url", ""))
        node = {
            "id": node_id,
            "label": node_label,
            "title": node_title,
            "type": node_type,
            "source_url": source_url,
            "url": source_url,
        }
        if node_type == "podcast":
            node["url"] = _podcast_graph_url(node, podcast_records=podcast_records)
        nodes[node_id] = node
    return nodes


def _episode_graph_links(
    graph: dict[str, Any], nodes: dict[str, dict[str, str]]
) -> tuple[dict, ...]:
    raw_links = graph.get("links")
    if not isinstance(raw_links, (list, tuple)):
        raise ImproperlyConfigured("The wiki graph link collection is invalid.")
    links: list[dict] = []
    for link in raw_links:
        if not isinstance(link, dict):
            raise ImproperlyConfigured("The wiki graph contains a malformed link.")
        source = link.get("source")
        target = link.get("target")
        kind = link.get("kind")
        weight = link.get("weight")
        if (
            not isinstance(source, str)
            or not source
            or not isinstance(target, str)
            or not target
            or source not in nodes
            or target not in nodes
            or not isinstance(kind, str)
            or not kind
            or isinstance(weight, bool)
            or not isinstance(weight, int)
            or weight < 1
        ):
            raise ImproperlyConfigured("The wiki graph contains an invalid link contract.")
        links.append({"source": source, "target": target, "kind": kind, "weight": weight})
    return tuple(links)


def _episode_graph_shell(episode: dict[str, Any], *, state: str) -> EpisodeGraph:
    title = episode.get("title")
    public_path = episode.get("public_path")
    if (
        not isinstance(title, str)
        or not title
        or not isinstance(public_path, str)
        or not public_path
        or safe_public_graph_url(public_path) != public_path
    ):
        raise ImproperlyConfigured("The podcast episode identity is invalid.")
    # ``public_path`` is the request/canonical identity owned by the route
    # layer.  The graph has its own output boundary: if the catalogue record
    # has enough stable identity to build the hierarchical route, use it;
    # otherwise preserve only an already-hierarchical fixture path.  A flat
    # podcast path is never exposed through this graph contract.
    url = _hierarchical_podcast_graph_path(episode)
    if not url and _PODCAST_GRAPH_PATH.fullmatch(public_path):
        url = public_path
    return EpisodeGraph(
        state=state,
        title=title,
        url=url,
        hub_id="",
        neighbors=(),
        raw_links=0,
        unique_neighbors=0,
    )


def unavailable_episode_graph(episode: dict[str, Any]) -> EpisodeGraph:
    """Return the safe request-time state for a known graph contract failure."""

    try:
        return _episode_graph_shell(episode, state="unavailable")
    except ImproperlyConfigured:
        return EpisodeGraph(
            state="unavailable",
            title="This episode",
            url="",
            hub_id="",
            neighbors=(),
            raw_links=0,
            unique_neighbors=0,
        )


@lru_cache(maxsize=2)
def _published_episode_graph_index(
    wiki_stamp: tuple[int, str],
    editorial_stamp: tuple[int, str],
    people_stamp: tuple[int, str],
) -> tuple[
    dict[str, dict[str, str]],
    dict[str, tuple[dict[str, Any], ...]],
    dict[str, tuple[dict[str, str], ...]],
    dict[str, tuple[dict[str, str], ...]],
]:
    held_graph = catalogue._synced_records(wiki_stamp, catalogue.WIKI_SOURCE_SLUG, "wiki_graph")
    graph = held_graph[0] if held_graph else {}
    podcasts = catalogue._synced_editorial("podcast", editorial_stamp, people_stamp)
    podcast_records = {item["slug"]: item for item in podcasts if "slug" in item}
    nodes = _episode_graph_nodes(graph, podcast_records=podcast_records)
    links = _episode_graph_links(graph, nodes)
    incident: dict[str, list[dict[str, Any]]] = {}
    for link in links:
        source = link["source"]
        target = link["target"]
        if source == target:
            continue
        incident.setdefault(source, []).append(link)
        incident.setdefault(target, []).append(link)
    by_id: dict[str, list[dict[str, str]]] = {}
    by_url: dict[str, list[dict[str, str]]] = {}
    for node in nodes.values():
        if node["type"] != "podcast":
            continue
        by_id.setdefault(node["id"], []).append(node)
        if node["source_url"]:
            by_url.setdefault(node["source_url"], []).append(node)
    return (
        nodes,
        {node_id: tuple(items) for node_id, items in incident.items()},
        {key: tuple(items) for key, items in by_id.items()},
        {key: tuple(items) for key, items in by_url.items()},
    )


def episode_graph(episode: dict[str, Any]) -> EpisodeGraph:
    """Resolve one episode against its exact typed public graph node.

    Resolution is deliberately path-and-type based.  Titles, season numbers,
    transcripts and source identities are not graph identity.  The graph is the
    one the database publishes, checked by the query that returns it; no
    request-time source or external graph service is consulted.
    """

    graph = catalogue.wiki_graph()
    podcasts = catalogue.podcasts()
    shell = _episode_graph_shell(episode, state="no_data")
    episode_public_path = episode["public_path"]
    incident_by_node: dict[str, tuple[dict[str, Any], ...]] | None = None
    podcast_by_id: dict[str, tuple[dict[str, str], ...]] | None = None
    podcast_by_url: dict[str, tuple[dict[str, str], ...]] | None = None
    if isinstance(podcasts, tuple):
        wiki_stamp = catalogue.synced_stamp(catalogue.WIKI_SOURCE_SLUG)
        editorial_stamp = catalogue.synced_stamp(catalogue.EDITORIAL_SOURCE_SLUG)
        people_stamp = catalogue.synced_stamp(catalogue.PEOPLE_SOURCE_SLUG)
        held_graph = (
            catalogue._synced_records(wiki_stamp, catalogue.WIKI_SOURCE_SLUG, "wiki_graph")
            if wiki_stamp[0]
            else ()
        )
        if (
            held_graph
            and held_graph[0] is graph
            and catalogue._synced_editorial("podcast", editorial_stamp, people_stamp) is podcasts
        ):
            nodes, incident_by_node, podcast_by_id, podcast_by_url = _published_episode_graph_index(
                wiki_stamp, editorial_stamp, people_stamp
            )
    if incident_by_node is None:
        podcast_records = {item["slug"]: item for item in podcasts if "slug" in item}
        nodes = _episode_graph_nodes(graph, podcast_records=podcast_records)
        links = _episode_graph_links(graph, nodes)
    episode_slug = episode.get("slug")
    episode_node_id = (
        f"podcast:{episode_slug}" if isinstance(episode_slug, str) and episode_slug else ""
    )
    if podcast_by_id is not None and podcast_by_url is not None:
        matched_by_id = podcast_by_id.get(episode_node_id, ()) if episode_node_id else ()
        matched_by_url = podcast_by_url.get(episode_public_path, ())
        if matched_by_id and matched_by_url:
            seen_ids: set[str] = set()
            merged: list[dict[str, str]] = []
            for node in (*matched_by_id, *matched_by_url):
                if node["id"] not in seen_ids:
                    seen_ids.add(node["id"])
                    merged.append(node)
            matches = tuple(merged)
        else:
            matches = matched_by_id or matched_by_url
    else:
        matches = tuple(
            node
            for node in nodes.values()
            if node["type"] == "podcast"
            and (node["id"] == episode_node_id or node["source_url"] == episode_public_path)
        )
    if not matches:
        return shell
    if len(matches) != 1:
        raise ImproperlyConfigured("The public graph has duplicate episode identities.")
    hub = matches[0]
    candidate_links = incident_by_node.get(hub["id"], ()) if incident_by_node is not None else links
    aggregate: dict[str, dict[str, Any]] = {}
    raw_incident_links = 0
    for link in candidate_links:
        if link["source"] != hub["id"] and link["target"] != hub["id"]:
            continue
        if link["source"] == link["target"]:
            continue
        neighbour_id = link["target"] if link["source"] == hub["id"] else link["source"]
        raw_incident_links += 1
        entry = aggregate.setdefault(
            neighbour_id,
            {"weight": 0, "raw_links": 0, "relation_kinds": set()},
        )
        entry["weight"] += link["weight"]
        entry["raw_links"] += 1
        entry["relation_kinds"].add(link["kind"])
    if not aggregate:
        return shell

    neighbours = tuple(
        EpisodeGraphNeighbour(
            id=node_id,
            label=nodes[node_id]["label"],
            title=nodes[node_id]["title"],
            type=nodes[node_id]["type"],
            url=nodes[node_id]["url"],
            relation_kinds=tuple(sorted(entry["relation_kinds"])),
            weight=entry["weight"],
            raw_links=entry["raw_links"],
        )
        for node_id, entry in sorted(
            aggregate.items(),
            key=lambda item: (
                -item[1]["weight"],
                nodes[item[0]]["label"],
                item[0],
            ),
        )
    )
    return EpisodeGraph(
        state="available",
        title=hub["label"],
        url=hub["url"],
        hub_id=hub["id"],
        neighbors=neighbours,
        raw_links=raw_incident_links,
        unique_neighbors=len(neighbours),
    )


# --- related episodes ---------------------------------------------------------
#
# Two episodes are related when the wiki files them under the same pages.  A
# wiki page node -- a concept (``wiki``) or one of the wiki's own guides,
# roadmaps and comparisons (``article``) -- is the only thing two episodes can
# share here: a guest is one person per episode, a book is not a wiki page, and
# a ``topic`` node is a search query rather than a page a chip could open.

#: The node types that count as a shared wiki concept.
RELATED_CONCEPT_TYPES = frozenset({"wiki", "article"})
#: How many related episodes an episode page offers.
RELATED_EPISODE_LIMIT = 5
#: How many shared concepts each related episode names as its reason.
RELATED_CONCEPT_CHIPS = 3


@dataclass(frozen=True, slots=True)
class SharedConcept:
    """One wiki page two episodes are both filed under."""

    label: str
    url: str


@dataclass(frozen=True, slots=True)
class RelatedEpisodeMatch:
    """One episode the graph relates to another, and the concepts it shares.

    ``concepts`` holds every shared concept, the one contributing most to
    ``score`` first, so a template can name the strongest reasons.
    """

    slug: str
    score: float
    concepts: tuple[SharedConcept, ...]


def _episode_concepts(
    nodes: dict[str, dict[str, str]],
    links: tuple[dict[str, Any], ...],
    podcasts: tuple[dict[str, Any], ...],
) -> dict[str, dict[str, int]]:
    """Map each published episode slug to its wiki concepts and their weight.

    An episode is matched to its graph node by the hierarchical route both are
    built to, the same identity :func:`episode_graph` resolves through, so a
    graph node the catalogue does not publish relates nothing.
    """

    slug_by_path = {
        path: record["slug"]
        for record in podcasts
        if isinstance(record, dict) and (path := _hierarchical_podcast_graph_path(record))
    }
    concepts: dict[str, dict[str, int]] = {}
    for link in links:
        for episode_id, concept_id in (
            (link["source"], link["target"]),
            (link["target"], link["source"]),
        ):
            episode_node = nodes[episode_id]
            concept_node = nodes[concept_id]
            if episode_node["type"] != "podcast" or concept_node["type"] not in (
                RELATED_CONCEPT_TYPES
            ):
                continue
            concept_url = concept_node["url"]
            if not concept_url.startswith("/wiki/") or "?" in concept_url:
                continue
            slug = slug_by_path.get(episode_node["url"])
            if slug is None:
                continue
            weights = concepts.setdefault(slug, {})
            weights[concept_id] = weights.get(concept_id, 0) + link["weight"]
    return concepts


@lru_cache(maxsize=2)
def _published_episode_concepts(
    wiki_stamp: tuple[int, str],
    editorial_stamp: tuple[int, str],
    people_stamp: tuple[int, str],
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, int]]]:
    held_graph = catalogue._synced_records(wiki_stamp, catalogue.WIKI_SOURCE_SLUG, "wiki_graph")
    graph = held_graph[0] if held_graph else {}
    podcasts = catalogue._synced_editorial("podcast", editorial_stamp, people_stamp)
    podcast_records = {item["slug"]: item for item in podcasts if "slug" in item}
    nodes = _episode_graph_nodes(graph, podcast_records=podcast_records)
    links = _episode_graph_links(graph, nodes)
    return nodes, _episode_concepts(nodes, links, podcasts)


def _current_episode_concepts() -> tuple[dict[str, dict[str, str]], dict[str, dict[str, int]]]:
    """The concept index for the graph and episodes the database publishes now.

    The index is built once per synced state of the three sources it reads;
    a graph or catalogue handed in some other way (a test's synthetic graph)
    is indexed on the spot.
    """

    graph = catalogue.wiki_graph()
    podcasts = catalogue.podcasts()
    wiki_stamp = catalogue.synced_stamp(catalogue.WIKI_SOURCE_SLUG)
    editorial_stamp = catalogue.synced_stamp(catalogue.EDITORIAL_SOURCE_SLUG)
    people_stamp = catalogue.synced_stamp(catalogue.PEOPLE_SOURCE_SLUG)
    if wiki_stamp[0] and isinstance(podcasts, tuple):
        held_graph = catalogue._synced_records(wiki_stamp, catalogue.WIKI_SOURCE_SLUG, "wiki_graph")
        if (
            held_graph
            and held_graph[0] is graph
            and catalogue._synced_editorial("podcast", editorial_stamp, people_stamp) is podcasts
        ):
            return _published_episode_concepts(wiki_stamp, editorial_stamp, people_stamp)
    podcast_records = {item["slug"]: item for item in podcasts if "slug" in item}
    nodes = _episode_graph_nodes(graph, podcast_records=podcast_records)
    links = _episode_graph_links(graph, nodes)
    return nodes, _episode_concepts(nodes, links, tuple(podcasts))


_CATALOGUE_WIKI_GRAPH = catalogue.wiki_graph
_CATALOGUE_PODCASTS = catalogue.podcasts

_EPISODE_GRAPH_DERIVED_CACHE: TieredTTLCache[
    Any, tuple[dict[str, dict[str, int]], dict[str, tuple[SharedConcept, ...]]]
] = TieredTTLCache(
    "wiki-episode-graph-derived",
    shared_ttl_seconds=600.0,
    invalidated_by_labels=WIKI_DERIVED_SOURCE_LABELS,
)


def _build_episode_graph_derived(
    wiki_stamp: tuple[int, str],
    editorial_stamp: tuple[int, str],
    people_stamp: tuple[int, str],
) -> tuple[dict[str, dict[str, int]], dict[str, tuple[SharedConcept, ...]]]:
    nodes, concepts = _published_episode_concepts(wiki_stamp, editorial_stamp, people_stamp)
    by_topic: dict[str, dict[str, int]] = {}
    by_episode: dict[str, tuple[SharedConcept, ...]] = {}
    for slug, episode_weights in concepts.items():
        if not episode_weights:
            continue
        ranked = sorted(
            episode_weights.items(),
            key=lambda item: (-item[1], nodes[item[0]]["label"], item[0]),
        )
        by_episode[slug] = tuple(
            SharedConcept(label=nodes[concept_id]["label"], url=nodes[concept_id]["url"])
            for concept_id, _ in ranked
        )
        for concept_id, weight in episode_weights.items():
            wiki_path = nodes[concept_id]["url"]
            if not wiki_path:
                continue
            topic_weights = by_topic.setdefault(wiki_path, {})
            topic_weights[slug] = topic_weights.get(slug, 0) + weight
    return by_topic, by_episode


def _episode_graph_derived(
    wiki_stamp: tuple[int, str],
    editorial_stamp: tuple[int, str],
    people_stamp: tuple[int, str],
) -> tuple[dict[str, dict[str, int]], dict[str, tuple[SharedConcept, ...]]]:
    return _EPISODE_GRAPH_DERIVED_CACHE.get_or_compute(
        (wiki_stamp, editorial_stamp, people_stamp),
        lambda: _build_episode_graph_derived(wiki_stamp, editorial_stamp, people_stamp),
    )


def episode_topics(slug: str, *, limit: int = RELATED_CONCEPT_CHIPS) -> tuple[SharedConcept, ...]:
    """The wiki pages an episode is filed under most strongly, strongest first.

    The same concept index the related-episode band reads; an episode the
    graph does not file anywhere has no topics.
    """

    if catalogue.wiki_graph is _CATALOGUE_WIKI_GRAPH and catalogue.podcasts is _CATALOGUE_PODCASTS:
        try:
            wiki_stamp = catalogue.synced_stamp(catalogue.WIKI_SOURCE_SLUG)
            editorial_stamp = catalogue.synced_stamp(catalogue.EDITORIAL_SOURCE_SLUG)
            people_stamp = catalogue.synced_stamp(catalogue.PEOPLE_SOURCE_SLUG)
        except Exception:
            wiki_stamp = editorial_stamp = people_stamp = (0, "")
        if wiki_stamp[0] and editorial_stamp[0]:
            _, by_episode = _episode_graph_derived(wiki_stamp, editorial_stamp, people_stamp)
            return by_episode.get(slug, ())[:limit]

    nodes, concepts = _current_episode_concepts()
    weights = concepts.get(slug)
    if not weights:
        return ()
    ranked = sorted(weights.items(), key=lambda item: (-item[1], nodes[item[0]]["label"], item[0]))
    return tuple(
        SharedConcept(label=nodes[concept_id]["label"], url=nodes[concept_id]["url"])
        for concept_id, _ in ranked[:limit]
    )


@lru_cache(maxsize=2)
def _published_topic_episode_weights(
    wiki_stamp: tuple[int, str],
    editorial_stamp: tuple[int, str],
    people_stamp: tuple[int, str],
) -> dict[str, dict[str, int]]:
    """Inverted index mapping each wiki ``public_path`` to ``{episode_slug: weight}``."""

    nodes, concepts = _published_episode_concepts(wiki_stamp, editorial_stamp, people_stamp)
    by_topic: dict[str, dict[str, int]] = {}
    for slug, episode_weights in concepts.items():
        for concept_id, weight in episode_weights.items():
            wiki_path = nodes[concept_id]["url"]
            if not wiki_path:
                continue
            topic_weights = by_topic.setdefault(wiki_path, {})
            topic_weights[slug] = topic_weights.get(slug, 0) + weight
    return by_topic


def topic_episode_weights(wiki_path: str) -> dict[str, int]:
    """Every published episode the graph files under one wiki page, and how strongly.

    The weight is the sum of the graph's link weights between the episode and
    the page -- the same concept index :func:`episode_topics` reads.  An
    episode filed under the page as one of its own topics (``podcast-topic``,
    weight 2) outweighs one the page merely cites (``wiki-chip``, weight 1);
    one that is both scores 3.
    """

    if catalogue.wiki_graph is _CATALOGUE_WIKI_GRAPH and catalogue.podcasts is _CATALOGUE_PODCASTS:
        try:
            wiki_stamp = catalogue.synced_stamp(catalogue.WIKI_SOURCE_SLUG)
            editorial_stamp = catalogue.synced_stamp(catalogue.EDITORIAL_SOURCE_SLUG)
            people_stamp = catalogue.synced_stamp(catalogue.PEOPLE_SOURCE_SLUG)
        except Exception:
            wiki_stamp = editorial_stamp = people_stamp = (0, "")
        if wiki_stamp[0] and editorial_stamp[0]:
            by_topic, _ = _episode_graph_derived(wiki_stamp, editorial_stamp, people_stamp)
            return dict(by_topic.get(wiki_path, {}))

    graph = catalogue.wiki_graph()
    podcasts = catalogue.podcasts()
    wiki_stamp = catalogue.synced_stamp(catalogue.WIKI_SOURCE_SLUG)
    editorial_stamp = catalogue.synced_stamp(catalogue.EDITORIAL_SOURCE_SLUG)
    people_stamp = catalogue.synced_stamp(catalogue.PEOPLE_SOURCE_SLUG)
    if wiki_stamp[0] and isinstance(podcasts, tuple):
        held_graph = catalogue._synced_records(wiki_stamp, catalogue.WIKI_SOURCE_SLUG, "wiki_graph")
        if (
            held_graph
            and held_graph[0] is graph
            and catalogue._synced_editorial("podcast", editorial_stamp, people_stamp) is podcasts
        ):
            return dict(
                _published_topic_episode_weights(wiki_stamp, editorial_stamp, people_stamp).get(
                    wiki_path, {}
                )
            )
    nodes, concepts = _current_episode_concepts()
    weights: dict[str, int] = {}
    for slug, episode_weights in concepts.items():
        total = sum(
            weight
            for concept_id, weight in episode_weights.items()
            if nodes[concept_id]["url"] == wiki_path
        )
        if total:
            weights[slug] = total
    return weights


@dataclass(frozen=True, slots=True)
class WikiFurtherReading:
    """A book or event a wiki page points to; an unlinked one keeps its name."""

    kind: str
    label: str
    url: str


@dataclass(frozen=True, slots=True)
class WikiRelationGroups:
    """The people, books and events a wiki page's body links to.

    Wiki topics come from the page's curated ``related:`` list instead
    (:func:`wiki_related_cards`), and episodes from the knowledge graph
    (:func:`content.podcast_hub.topic_episodes`), which already covers every
    episode the body cites.
    """

    people: tuple[dict[str, str], ...]
    further: tuple[WikiFurtherReading, ...]


def wiki_relation_groups(record: dict[str, Any]) -> WikiRelationGroups:
    """Sort one wiki page's body links by what they point at, each target once."""

    people_by_path = catalogue.chip_people_by_path()
    people: dict[str, dict[str, str]] = {}
    further: dict[str, WikiFurtherReading] = {}
    for relation in record.get("relations") or ():
        kind = relation.get("type", "")
        label = " ".join(str(relation.get("label", "")).split())
        path = str(relation.get("href") or "").split("#", 1)[0]
        if kind == "person" and path:
            person = people_by_path.get(path) or {}
            people.setdefault(
                path, {"name": str(person.get("title") or label), "public_path": path}
            )
        elif kind in ("book", "event") and label:
            key = path or f"{kind}:{label.casefold()}"
            further.setdefault(key, WikiFurtherReading(kind=kind, label=label, url=path))
    return WikiRelationGroups(people=tuple(people.values()), further=tuple(further.values()))


@dataclass(frozen=True, slots=True)
class WikiTopicCard:
    """One wiki page a page's curated ``related:`` list names: its title and lede."""

    title: str
    summary: str
    url: str


def wiki_related_cards(
    record: dict[str, Any], *, pages: tuple[dict[str, Any], ...]
) -> tuple[WikiTopicCard, ...]:
    """The pages ``record``'s curated ``related:`` front matter names, in its order.

    The sync resolves each name to a slug (``content.sync_parsers.podwiki``);
    the title and lede are read from the target page itself, so a card always
    names the page as the page names itself.
    """

    related_slugs = record.get("related") or ()
    if not related_slugs:
        return ()
    from . import wiki_reader

    if pages is wiki_reader.wiki_pages():
        by_slug = wiki_reader.wiki_pages_by_slug()
    else:
        by_slug = {page["slug"]: page for page in pages}
    return tuple(
        WikiTopicCard(
            title=page["title"], summary=str(page.get("summary", "")), url=page["public_path"]
        )
        for slug in related_slugs
        if (page := by_slug.get(slug)) is not None
    )


@dataclass(frozen=True, slots=True)
class EpisodeConnections:
    """What an episode's graph node offers a reader, in reader terms.

    ``topics`` are the wiki pages the episode is filed under or cited by,
    strongest first; ``reading`` the articles, books and events linked to it.
    The guests (already on the page's guest cards), other episodes (the
    related-episodes block) and search-only topics (no page to open) are left
    out, and no graph relation kind or weight reaches the page.
    """

    topics: tuple[WikiTopicCard, ...]
    reading: tuple[WikiTopicCard, ...]


def episode_connections(
    graph: EpisodeGraph, *, pages: tuple[dict[str, Any], ...]
) -> EpisodeConnections:
    """Sort an episode's graph neighbours into topics and further reading."""

    from . import wiki_reader

    if pages is wiki_reader.wiki_pages():
        by_path = wiki_reader.wiki_pages_by_path()
    else:
        by_path = {page["public_path"]: page for page in pages}
    topics: dict[str, WikiTopicCard] = {}
    reading: dict[str, WikiTopicCard] = {}
    groups = {"wiki": topics, "article": reading, "book": reading, "event": reading}
    for neighbour in graph.neighbors:
        group = groups.get(neighbour.type)
        if group is reading and neighbour.url.startswith("/wiki/"):
            # A graph "article" that is a wiki page is a topic: it is drawn as
            # the wiki's own topic card, not as a reading row.
            group = topics
        if group is None or not neighbour.url or neighbour.url in group:
            continue
        page = by_path.get(neighbour.url) or {}
        group[neighbour.url] = WikiTopicCard(
            title=neighbour.label,
            summary=str(page.get("summary", "")),
            url=neighbour.url,
        )
    return EpisodeConnections(topics=tuple(topics.values()), reading=tuple(reading.values()))


def related_episode_matches(
    episode: dict[str, Any],
    *,
    limit: int = RELATED_EPISODE_LIMIT,
) -> tuple[RelatedEpisodeMatch, ...]:
    """Rank the episodes that share wiki concepts with ``episode``.

    Each concept both episodes are filed under contributes the weaker of the
    two link weights (how strongly *both* episodes are about it), scaled by how
    rare the concept is across episodes: ``log(1 + episodes / episodes_on_it)``.
    Without that scale a page like "Machine Learning", which ninety episodes
    share, would relate everything to everything.  Ties fall to the more
    shared concepts, then to the newer episode in the podcast's own order.
    The current episode is never its own match.
    """

    slug = episode.get("slug", "") if isinstance(episode, dict) else ""
    if isinstance(slug, str) and slug:
        try:
            wiki_stamp = catalogue.synced_stamp(catalogue.WIKI_SOURCE_SLUG)
            editorial_stamp = catalogue.synced_stamp(catalogue.EDITORIAL_SOURCE_SLUG)
            people_stamp = catalogue.synced_stamp(catalogue.PEOPLE_SOURCE_SLUG)
        except Exception:
            wiki_stamp = editorial_stamp = people_stamp = (0, "")
        else:
            if wiki_stamp[0] and editorial_stamp[0]:
                graph = catalogue.wiki_graph()
                podcasts = catalogue.podcasts()
                if isinstance(podcasts, tuple):
                    held_graph = catalogue._synced_records(
                        wiki_stamp, catalogue.WIKI_SOURCE_SLUG, "wiki_graph"
                    )
                    if (
                        held_graph
                        and held_graph[0] is graph
                        and catalogue._synced_editorial("podcast", editorial_stamp, people_stamp)
                        is podcasts
                        and {item.get("slug") for item in podcasts if isinstance(item, dict)}
                        >= {slug}
                    ):
                        return _cached_related_matches(
                            wiki_stamp, editorial_stamp, people_stamp, slug, limit
                        )
    return _related_episode_matches(episode, limit=limit)


@lru_cache(maxsize=2)
def _published_related_index(
    wiki_stamp: tuple[int, str],
    editorial_stamp: tuple[int, str],
    people_stamp: tuple[int, str],
) -> tuple[
    dict[str, dict[str, str]],
    dict[str, dict[str, int]],
    dict[str, float],
    dict[str, tuple[tuple[str, int], ...]],
    dict[str, int],
]:
    """Precomputed IDF weights, inverted concept postings, and newest-first order.

    Built once per synced stamp so every cold episode detail miss ranks only
    episodes that actually share a concept, without rescanning the full catalogue.
    """

    nodes, concepts = _published_episode_concepts(wiki_stamp, editorial_stamp, people_stamp)
    episode_total = len(concepts)
    reach: dict[str, int] = {}
    for weights in concepts.values():
        for concept_id in weights:
            reach[concept_id] = reach.get(concept_id, 0) + 1
    idf_by_concept = {
        concept_id: log(1 + episode_total / count) for concept_id, count in reach.items()
    }
    podcasts = catalogue._synced_editorial("podcast", editorial_stamp, people_stamp)
    newest_first = {
        record["slug"]: index for index, record in enumerate(ordered_podcasts(podcasts))
    }
    postings: dict[str, list[tuple[str, int]]] = {}
    for slug, weights in concepts.items():
        if slug not in newest_first:
            continue
        for concept_id, weight in weights.items():
            postings.setdefault(concept_id, []).append((slug, weight))
    episodes_by_concept = {concept_id: tuple(items) for concept_id, items in postings.items()}
    return nodes, concepts, idf_by_concept, episodes_by_concept, newest_first


@lru_cache(maxsize=512)
def _cached_related_matches(
    wiki_stamp: tuple[int, str],
    editorial_stamp: tuple[int, str],
    people_stamp: tuple[int, str],
    slug: str,
    limit: int,
) -> tuple[RelatedEpisodeMatch, ...]:
    """The related-episode ranking for one slug, keyed by the stamps it reads.

    Uses the stamp-cached inverted concept index so cold misses touch only
    episodes sharing at least one concept with ``slug``, returning identical
    rankings and scores.
    """

    nodes, concepts, idf_by_concept, episodes_by_concept, newest_first = _published_related_index(
        wiki_stamp, editorial_stamp, people_stamp
    )
    own = concepts.get(slug)
    if not own:
        return ()
    shared_by_candidate: dict[str, list[tuple[float, str]]] = {}
    for concept_id, own_weight in own.items():
        idf = idf_by_concept[concept_id]
        for other_slug, other_weight in episodes_by_concept.get(concept_id, ()):
            if other_slug == slug:
                continue
            contribution = min(own_weight, other_weight) * idf
            shared_by_candidate.setdefault(other_slug, []).append((contribution, concept_id))
    candidates: list[tuple[float, int, int, str, tuple[SharedConcept, ...]]] = []
    for other_slug, shared in shared_by_candidate.items():
        shared.sort(key=lambda item: (-item[0], nodes[item[1]]["label"], item[1]))
        candidates.append(
            (
                sum(contribution for contribution, _ in shared),
                len(shared),
                newest_first[other_slug],
                other_slug,
                tuple(
                    SharedConcept(label=nodes[concept_id]["label"], url=nodes[concept_id]["url"])
                    for _, concept_id in shared
                ),
            )
        )
    candidates.sort(key=lambda item: (-round(item[0], 9), -item[1], item[2], item[3]))
    return tuple(
        RelatedEpisodeMatch(slug=other_slug, score=score, concepts=shared_concepts)
        for score, _, _, other_slug, shared_concepts in candidates[:limit]
    )


def _related_episode_matches(
    episode: dict[str, Any],
    *,
    limit: int = RELATED_EPISODE_LIMIT,
) -> tuple[RelatedEpisodeMatch, ...]:

    nodes, concepts = _current_episode_concepts()
    own = concepts.get(episode.get("slug", ""))
    if not own:
        return ()
    episode_total = len(concepts)
    reach: dict[str, int] = {}
    for weights in concepts.values():
        for concept_id in weights:
            reach[concept_id] = reach.get(concept_id, 0) + 1
    newest_first = {
        record["slug"]: index for index, record in enumerate(ordered_podcasts(catalogue.podcasts()))
    }
    candidates: list[tuple[float, int, int, str, tuple[SharedConcept, ...]]] = []
    for slug, weights in concepts.items():
        if slug == episode["slug"] or slug not in newest_first:
            continue
        shared = [
            (min(own[concept_id], weight) * log(1 + episode_total / reach[concept_id]), concept_id)
            for concept_id, weight in weights.items()
            if concept_id in own
        ]
        if not shared:
            continue
        shared.sort(key=lambda item: (-item[0], nodes[item[1]]["label"], item[1]))
        candidates.append(
            (
                sum(contribution for contribution, _ in shared),
                len(shared),
                newest_first[slug],
                slug,
                tuple(
                    SharedConcept(label=nodes[concept_id]["label"], url=nodes[concept_id]["url"])
                    for _, concept_id in shared
                ),
            )
        )
    candidates.sort(key=lambda item: (-round(item[0], 9), -item[1], item[2], item[3]))
    return tuple(
        RelatedEpisodeMatch(slug=slug, score=score, concepts=shared_concepts)
        for score, _, _, slug, shared_concepts in candidates[:limit]
    )


def _graph() -> dict[str, Any]:
    return catalogue.wiki_graph()


def graph_nodes() -> tuple[dict[str, Any], ...]:
    return tuple(_graph().get("nodes", ()))


def node_connections() -> dict[str, int]:
    """Count the edges each node sits on, from the graph's own links."""

    connections: dict[str, int] = {}
    for link in _graph().get("links", ()):
        weight = int(link.get("weight", 1))
        for end in ("source", "target"):
            node_id = str(link.get(end, ""))
            if node_id:
                connections[node_id] = connections.get(node_id, 0) + weight
    return connections


def graph_groups() -> tuple[GraphGroup, ...]:
    """Group every graph node by its type, in the order the page presents them.

    Inside a group the busiest nodes come first — the ones the graph itself
    puts on the most edges — and the rest keep the order the data carries them
    in, which is by title.
    """

    grouped: dict[str, list[dict[str, Any]]] = {key: [] for key, _title, _text, _to in GRAPH_GROUPS}
    for node in graph_nodes():
        node_type = str(node.get("type", ""))
        if node_type not in grouped:
            raise ImproperlyConfigured(
                f"The wiki graph carries an unknown node type: {node_type!r}"
            )
        grouped[node_type].append(node)
    connections = node_connections()
    groups: list[GraphGroup] = []
    for key, title, description, browse in GRAPH_GROUPS:
        nodes = grouped[key]
        busiest = sorted(
            nodes,
            key=lambda node: (-connections.get(str(node["id"]), 0), str(node["title"])),
        )[:GROUP_ENTRY_POINTS]
        entries = tuple(busiest)
        chosen = {str(node["id"]) for node in entries}
        groups.append(
            GraphGroup(
                key=key,
                title=title,
                description=description,
                browse=GraphBrowse(url_name=browse[0], label=browse[1]) if browse else None,
                entries=entries,
                rest=tuple(node for node in nodes if str(node["id"]) not in chosen),
            )
        )
    return tuple(groups)


def graph_totals() -> tuple[GraphTotal, ...]:
    """Return the graph's headline counts, and fail loudly when one is missing."""

    counts = _graph().get("counts", {})
    totals: list[GraphTotal] = []
    for key, label in GRAPH_TOTALS:
        value = counts.get(key)
        if not isinstance(value, int):
            raise ImproperlyConfigured(f"The wiki graph has no {key} count.")
        totals.append(GraphTotal(value=f"{value:,}", label=label))
    return tuple(totals)


def busiest_neighbourhood() -> GraphNeighbourhood:
    """Return the wiki page with the most wiki neighbours, and the ring around it.

    The hub, its neighbours and their order are all read from the graph's own
    edges; only the ring coordinates are a layout constant.
    """

    nodes_by_id = {str(node["id"]): node for node in graph_nodes()}
    neighbours: dict[str, dict[str, int]] = {}
    for link in _graph().get("links", ()):
        source = str(link.get("source", ""))
        target = str(link.get("target", ""))
        if not source.startswith("wiki:") or not target.startswith("wiki:") or source == target:
            continue
        weight = int(link.get("weight", 1))
        neighbours.setdefault(source, {})
        neighbours.setdefault(target, {})
        neighbours[source][target] = neighbours[source].get(target, 0) + weight
        neighbours[target][source] = neighbours[target].get(source, 0) + weight
    if not neighbours:
        raise ImproperlyConfigured("The wiki graph carries no edges between wiki pages.")

    hub_id = max(neighbours, key=lambda node_id: (len(neighbours[node_id]), node_id))
    hub = nodes_by_id.get(hub_id)
    if hub is None:
        raise ImproperlyConfigured(f"The wiki graph links to a node it does not carry: {hub_id}")
    ranked = sorted(
        neighbours[hub_id].items(),
        key=lambda item: (-item[1], str(nodes_by_id.get(item[0], {}).get("title", item[0]))),
    )
    if len(ranked) < NEIGHBOURHOOD_SPOKES:
        raise ImproperlyConfigured(
            f"{hub_id} has {len(ranked)} wiki neighbours, fewer than the {NEIGHBOURHOOD_SPOKES} "
            "the graph plots."
        )
    spokes = []
    for node_id, _weight in ranked[:NEIGHBOURHOOD_SPOKES]:
        neighbour = nodes_by_id.get(node_id)
        if neighbour is None:
            raise ImproperlyConfigured(
                f"The wiki graph links to a node it does not carry: {node_id}"
            )
        spokes.append(GraphPoint(title=str(neighbour["title"]), url=str(neighbour["url"])))
    return GraphNeighbourhood(
        title=str(hub["title"]),
        url=str(hub["url"]),
        spokes=tuple(spokes),
        connections=len(ranked),
        layouts=ring_layouts(
            GraphPoint(title=str(hub["title"]), url=str(hub["url"])),
            tuple(spokes),
            # Unlike the homepage, which draws eight hand-picked short titles,
            # this hub is whatever the data makes busiest, so a long label wraps
            # in the wide frame too instead of growing past its neighbours.
            wide_wrap_over=WIDE_WRAP_OVER,
        ),
    )


# ---------------------------------------------------------------------------
# Citations
#
# The sync writes a resolved ``[[cite:...]]`` token as a footnote-style
# ``[^label](href)`` link (``projection_helpers.WIKI_CITATION_LINK``).  The page
# draws each as a numbered superscript reference, Wikipedia-style, and lists the
# sources once at the foot of the article body.  A source cited again reuses its
# number, and a reference sticks to the sentence before it: the space before it
# goes, and trailing punctuation moves in front of it.
# ---------------------------------------------------------------------------

_CITATION_RUN = re.compile(r"[ \t]*((?:\[\^[^]]+\]\([^)\s]+\)[ \t]*)+)([.,;:!?](?![\w]))?[ \t]*")
_CITATION = re.compile(r"\[\^([^]]+)\]\(([^)\s]+)\)")


@dataclass(frozen=True, slots=True)
class WikiSource:
    """One source a wiki page cites: its number, title, link and first use."""

    number: int
    title: str
    url: str

    @property
    def note_id(self) -> str:
        return f"cite-note-{self.number}"

    @property
    def first_ref_id(self) -> str:
        return f"cite-ref-{self.number}"


@dataclass(frozen=True, slots=True)
class WikiCitations:
    """A page's blocks with references drawn in, and the sources they number."""

    body: tuple[dict[str, Any], ...]
    closing: tuple[dict[str, Any], ...]
    sources: tuple[WikiSource, ...]


_podcast_titles_cache: tuple[tuple[dict[str, Any], ...], dict[str, str]] | None = None


def _podcast_titles_by_path() -> dict[str, str]:
    global _podcast_titles_cache
    podcasts = catalogue.podcasts()
    if _podcast_titles_cache is not None and _podcast_titles_cache[0] is podcasts:
        return _podcast_titles_cache[1]
    titles = {
        str(record.get("public_path")): str(record.get("title") or "")
        for record in podcasts
        if record.get("public_path")
    }
    _podcast_titles_cache = (podcasts, titles)
    return titles


def wiki_citations(
    body: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    closing: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
) -> WikiCitations:
    """Number ``body`` and ``closing``'s citations in reading order.

    A block that cites anything gains ``html``, its rendered paragraph; every
    other block is passed through untouched (the stored record is never
    mutated).  A source is titled as its episode titles itself, falling back to
    the label the wiki gave it.
    """

    from django.utils.html import format_html
    from django.utils.safestring import mark_safe

    from core.templatetags.public import public_text

    titles = _podcast_titles_by_path()
    sources: dict[str, WikiSource] = {}
    uses: dict[int, int] = {}

    def reference(label: str, url: str) -> str:
        source = sources.get(url)
        if source is None:
            title = titles.get(url.split("#", 1)[0]) or " ".join(label.split())
            source = WikiSource(number=len(sources) + 1, title=title, url=url)
            sources[url] = source
        uses[source.number] = uses.get(source.number, 0) + 1
        use = uses[source.number]
        ref_id = source.first_ref_id if use == 1 else f"{source.first_ref_id}-{use}"
        return format_html(
            # The word joiner keeps the reference on the line of the word it follows.
            '\u2060<sup class="wiki-cite" id="{}"><a href="#{}" title="{}" aria-label="{}">'
            "[{}]</a></sup>",
            ref_id,
            source.note_id,
            source.title,
            f"Source {source.number}: {source.title}",
            source.number,
        )

    def render(markdown: str) -> str:
        parts: list[str] = []
        position = 0
        for run in _CITATION_RUN.finditer(markdown):
            before = markdown[position : run.start()]
            punctuation = run.group(2) or ""
            if punctuation and before.rstrip()[-1:] in tuple(".,;:!?"):
                punctuation = ""  # "proof. [1]." keeps the sentence's own stop
            parts.append(public_text(before + punctuation))
            parts.extend(reference(*cite.groups()) for cite in _CITATION.finditer(run.group(1)))
            position = run.end()
            following = markdown[position : position + 1]
            spaced = run.group(0)[-1:].isspace()
            if markdown.startswith("[^", position):
                continue  # the next run of references follows on directly
            if following and (spaced or following.isalnum() or following in "[(\"'*_"):
                parts.append(" ")
        parts.append(public_text(markdown[position:]))
        return mark_safe("".join(parts))

    def walk(blocks) -> tuple[dict[str, Any], ...]:
        result = []
        for block in blocks:
            markdown = block.get("markdown")
            if isinstance(markdown, str) and _CITATION.search(markdown):
                block = {**block, "html": render(markdown)}
            result.append(block)
        return tuple(result)

    drawn_body = walk(body)
    drawn_closing = walk(closing)
    return WikiCitations(body=drawn_body, closing=drawn_closing, sources=tuple(sources.values()))


def episode_topic_further(
    topics: tuple[WikiTopicCard, ...],
    *,
    pages: tuple[dict[str, Any], ...],
    strongest: int = 3,
    per_kind: int = 3,
) -> tuple[WikiFurtherReading, ...]:
    """The books and events the episode's strongest wiki topics point to.

    The episode's own graph seldom links a book or an event directly, but the
    wiki pages it is filed under do.  Their books and events are taken from
    the ``strongest`` topics in rank order, each once, at most ``per_kind`` of
    each kind, so the page offers a short, ranked list rather than every
    neighbour of every topic.
    """

    from . import wiki_reader

    if pages is wiki_reader.wiki_pages():
        by_path = wiki_reader.wiki_pages_by_path()
    else:
        by_path = {page["public_path"]: page for page in pages}
    kept: dict[str, WikiFurtherReading] = {}
    counts = {"book": 0, "event": 0}
    for topic in topics[:strongest]:
        page = by_path.get(topic.url)
        if not page:
            continue
        for item in wiki_relation_groups(page).further:
            key = item.url or f"{item.kind}:{item.label.casefold()}"
            if key in kept or counts.get(item.kind, per_kind) >= per_kind:
                continue
            kept[key] = item
            counts[item.kind] += 1
    return tuple(kept.values())


#: Cross-worker cache for one wiki detail page's derived fragments (related
#: cards, citations, person links, further reading, episode cards).
#:
#: A warm anonymous render used to recompute all of these per request (the
#: citations markdown pass, the person-link regex pass, the episode-card
#: composition) and to pay the fallback people index its own shared-cache
#: round trip beside the prefetched stamps.  Every fragment is deterministic
#: in the synced state, so one entry per ``(slug, stamps)`` serves every
#: worker until a write to one of the source families replaces the
#: generation.  The process-local tier keeps a steady-state render to the one
#: batched stamp prefetch; values must pickle (the shared tier);
#: every fragment type is a module-level frozen dataclass, a tuple of them,
#: or plain dicts/tuples of strings.
_WIKI_DETAIL_CACHE: TieredTTLCache[Any, WikiDetailFragments] = TieredTTLCache(
    "wiki-detail-fragments",
    shared_ttl_seconds=600.0,
    invalidated_by_labels=WIKI_DERIVED_SOURCE_LABELS,
)


class _WikiPageNotFound(Exception):
    """Sentinel raised inside ``TieredTTLCache.get_or_compute`` so 404s are never cached."""


@dataclass(frozen=True, slots=True)
class WikiDetailFragments:
    """Everything ``wiki_detail`` derives from one wiki page, pre-rendered to draw.

    Pre-rendering the prose blocks, sources, related cards, episode timeline
    and further-reading sections once per synced state avoids re-running
    dozens of episode-card template includes on every worker-cold or warm
    render (where unpickled ``HubEpisode`` instances would otherwise miss
    process-local identity caches and trigger extra catalogue/media SQL).
    Every field is plain data (strings, ints, tuples and a flat metadata dict),
    so the entry pickles cleanly into the shared tier.
    """

    page_meta: dict[str, Any]
    related_cards: tuple[WikiTopicCard, ...]
    topic_chips: tuple[WikiTopicCard, ...]
    wiki_sources: tuple[WikiSource, ...]
    further: tuple[WikiFurtherReading, ...]
    body_html: str
    sources_html: str
    related_html: str
    episodes_html: str
    reading_html: str
    closing_html: str


def _wiki_detail_stamps() -> tuple[Any, ...]:
    """The stamps every wiki detail fragment derives from.

    The wiki pages themselves, the wiki graph/singletons, the editorial
    collections (podcasts, articles, books, media), the people catalogue, and
    the published events: a move in any of them rebuilds the fragments instead
    of serving a stale mix.  The events part leaves out the registration-count
    tables (:func:`content.wiki_reader.wiki_event_stamp`): a signup used to
    rebuild every wiki page although none of them is count-sensitive.
    """

    from . import wiki_reader

    try:
        wiki_singleton_stamp = catalogue.synced_stamp(catalogue.WIKI_SOURCE_SLUG)
    except Exception:
        wiki_singleton_stamp = (0, "")
    try:
        editorial_stamp = catalogue.synced_stamp(catalogue.EDITORIAL_SOURCE_SLUG)
    except Exception:
        editorial_stamp = (0, "")
    try:
        people_stamp = catalogue.synced_stamp(catalogue.PEOPLE_SOURCE_SLUG)
    except Exception:
        people_stamp = (0, "")
    return (
        wiki_reader.wiki_sync_stamp(),
        wiki_singleton_stamp,
        editorial_stamp,
        people_stamp,
        wiki_event_stamp(),
    )


def _related_cards_from_meta(page: Mapping[str, Any]) -> tuple[WikiTopicCard, ...]:
    """Build related topic cards from lightweight ``(title, summary, public_path)`` metadata."""

    related_slugs = page.get("related") or ()
    if not related_slugs:
        return ()
    from . import wiki_reader

    meta_by_slug = wiki_reader.wiki_card_meta_by_slug()
    cards: list[WikiTopicCard] = []
    for slug in related_slugs:
        meta = meta_by_slug.get(str(slug))
        if meta is not None:
            title, summary, public_path = meta
            cards.append(WikiTopicCard(title=title, summary=summary, url=public_path))
    return tuple(cards)


def _build_wiki_detail_fragments(
    page: Mapping[str, Any],
    *,
    topic_chips: int,
    episodes_fold: int = 10,
) -> WikiDetailFragments:
    """Derive and pre-render one wiki page's fragments (see :class:`WikiDetailFragments`)."""

    from django.template.loader import render_to_string
    from django.utils.html import escape

    from .podcast_hub import topic_episodes
    from .topic_reading import articles_citing, topic_reading
    from .wiki_person_links import wiki_person_links
    from .wiki_roadmaps import render_roadmap

    related_cards = _related_cards_from_meta(page)
    blocks = list(page.get("blocks") or ())
    start = next(
        (
            index
            for index, block in enumerate(blocks)
            if block.get("kind") == "heading"
            and str(block.get("text", "")).strip().casefold() == "related pages"
        ),
        None,
    )
    closing: list[dict[str, Any]] = []
    if start is not None and related_cards:
        end = next(
            (
                index
                for index in range(start + 1, len(blocks))
                if blocks[index].get("kind") == "heading"
                and blocks[index].get("level", 2) <= blocks[start].get("level", 2)
            ),
            len(blocks),
        )
        blocks, closing = blocks[:start], blocks[end:]
    citations = wiki_citations(blocks, closing)
    people_linked = wiki_person_links(page, citations.body, citations.closing)
    further = wiki_relation_groups(dict(page)).further
    public_path = str(page["public_path"])
    title = str(page["title"])
    reading = topic_reading(
        [*articles_citing(public_path), *(item.url for item in further)],
        event_titles=(item.label for item in further if item.kind == "event" and not item.url),
    )
    episodes = topic_episodes(public_path)

    roadmap_html = render_roadmap(str(page.get("slug") or ""), people_linked.body)
    body_html = roadmap_html or render_to_string(
        "public/_prose_body.html", {"blocks": people_linked.body}
    )
    if citations.sources:
        items = "".join(
            f'<li id="{escape(source.note_id)}">'
            f'<a class="wiki-source-back" href="#{escape(source.first_ref_id)}" '
            f'aria-label="Back to reference {source.number} in the text">&#8617;&#xFE0E;</a> '
            f'<a class="app-link" href="{escape(source.url)}">{escape(source.title)}</a>'
            "</li>"
            for source in citations.sources
        )
        sources_html = (
            '<section class="wiki-sources" id="sources" aria-labelledby="sources-heading">'
            '<h2 class="wiki-section-title" id="sources-heading">Sources</h2>'
            f"<ol>{items}</ol></section>"
        )
    else:
        sources_html = ""

    if related_cards:
        cards_html = str(
            render_to_string("public/_related_cards.html", {"related_cards": related_cards})
        )
        related_html = (
            '<section class="wiki-related shell-breakout shell-breakout-cards" '
            'id="related-pages" aria-labelledby="related-heading">'
            '<h2 class="wiki-section-title" id="related-heading">Related topics</h2>'
            f"{cards_html}</section>"
        )
    else:
        related_html = ""

    if episodes:
        timeline_html = str(
            render_to_string("public/_podcast_episode_timeline.html", {"items": episodes})
        )
        more_html = (
            '<p class="band-more">'
            '<button class="band-link wiki-episodes-more" type="button" '
            "data-wiki-episodes-more hidden>"
            f"Show all {len(episodes)} episodes"
            "</button></p>"
            if len(episodes) > episodes_fold
            else ""
        )
        episodes_html = (
            '<section class="wiki-episodes shell-breakout shell-breakout-cards" '
            'id="episodes" aria-labelledby="episodes-heading" data-wiki-episodes>'
            '<h2 class="wiki-section-title" id="episodes-heading">'
            f"Podcast episodes about {escape(title)}</h2>"
            f"{timeline_html}{more_html}</section>"
        )
    else:
        episodes_html = ""

    reading_html = (
        str(
            render_to_string(
                "public/_topic_reading.html",
                {
                    "reading": reading,
                    "subject": title,
                    "heading_class": "wiki-section-title",
                    "breakout": True,
                },
            )
        )
        if reading
        else ""
    )
    closing_html = (
        str(render_to_string("public/_prose_body.html", {"blocks": people_linked.closing}))
        if people_linked.closing
        else ""
    )
    page_meta = {
        "slug": str(page.get("slug") or ""),
        "roadmap": roadmap_html is not None,
        "public_path": public_path,
        "title": title,
        "summary": str(page.get("summary") or ""),
        "source_path": str(page.get("source_path") or ""),
        "last_updated": str(page.get("last_updated") or ""),
        "unresolved_fragment_ids": tuple(
            str(fragment) for fragment in (page.get("unresolved_fragment_ids") or ())
        ),
    }
    return WikiDetailFragments(
        page_meta=page_meta,
        related_cards=related_cards,
        topic_chips=related_cards[:topic_chips],
        wiki_sources=citations.sources,
        further=further,
        body_html=body_html,
        sources_html=sources_html,
        related_html=related_html,
        episodes_html=episodes_html,
        reading_html=reading_html,
        closing_html=closing_html,
    )


def _prefetch_wiki_miss_dependencies(stamps: tuple[Any, ...], slug: str | None = None) -> None:
    """Batch shared-cache reads needed only when building a cold wiki page.

    Runs inside the detail-cache compute callback (shared miss only), so a
    shared hit pays nothing extra. The person-links pair rides in the same
    ``get_many`` as the episode-graph, person-paths and registration-count
    entries; ``SharedTTLCache.get_many_or_compute`` consumes the prefetched
    pair with no second round trip. Keys only; values and invalidation are
    unchanged.
    """

    from core.ttl_cache import prefetch_shared_entries
    from events import queries as event_queries

    _, wiki_singleton_stamp, editorial_stamp, people_stamp, wiki_event_stamp_val = stamps
    entries: list[tuple[Any, Any]] = []
    if wiki_singleton_stamp[0] and editorial_stamp[0]:
        entries.append(
            (
                _EPISODE_GRAPH_DERIVED_CACHE._shared,
                (wiki_singleton_stamp, editorial_stamp, people_stamp),
            )
        )
    if people_stamp[0]:
        entries.append((catalogue._PERSON_PATHS_CACHE, people_stamp))
    try:
        pub_stamp = event_queries._published_records_stamp()
    except Exception:
        pub_stamp = ()
        event_queries = None  # type: ignore[assignment]
    if pub_stamp and event_queries is not None:
        pos = event_queries._REGISTRATION_STAMP_POSITIONS
        base_stamp = tuple(p for i, p in enumerate(pub_stamp) if i not in pos)
        reg_stamp = tuple(pub_stamp[i] for i in pos)
        entries.append((event_queries._REGISTRATION_COUNTS_SHARED, (base_stamp, reg_stamp)))
    try:
        from .wiki_person_links import _WIKI_PEOPLE_CACHE

        credited_stamps = (editorial_stamp, people_stamp, wiki_event_stamp_val)
        if slug:
            entries.append((_WIKI_PEOPLE_CACHE, ("structured", slug, credited_stamps)))
        entries.append((_WIKI_PEOPLE_CACHE, ("credited", credited_stamps)))
    except Exception:
        pass
    if entries:
        prefetch_shared_entries(entries)


def wiki_detail_fragments(
    page: Mapping[str, Any],
    *,
    topic_chips: int,
    episodes_fold: int = 10,
) -> WikiDetailFragments:
    """One wiki page's derived fragments, cached per synced state."""

    from core.request_cache import memoized

    slug = str(page.get("slug") or "")

    def read() -> WikiDetailFragments:
        stamps = _wiki_detail_stamps()

        def compute() -> WikiDetailFragments:
            _prefetch_wiki_miss_dependencies(stamps, slug)
            return _build_wiki_detail_fragments(
                page, topic_chips=topic_chips, episodes_fold=episodes_fold
            )

        return _WIKI_DETAIL_CACHE.get_or_compute(
            ("wiki-detail", slug, topic_chips, episodes_fold, stamps),
            compute,
        )

    return memoized(
        f"content.wiki_content.wiki_detail_fragments:{slug}:{topic_chips}:{episodes_fold}",
        read,
    )


def wiki_detail_fragments_by_slug(
    slug: str,
    *,
    topic_chips: int,
    episodes_fold: int = 10,
) -> WikiDetailFragments | None:
    """Look up or build one wiki page's fragments by ``slug``; ``None`` when unpublished.

    Checking ``_WIKI_DETAIL_CACHE`` on the prefetched stamps before touching
    ``wiki_reader.wiki_page`` lets a cold worker answer a warm shared entry
    with zero SQL queries; a 404 slug raises a local sentinel inside the
    compute callback so absent slugs are never written to Redis.
    """

    if not slug:
        return None
    from core.request_cache import memoized

    from . import wiki_reader

    def read() -> WikiDetailFragments | None:
        stamps = _wiki_detail_stamps()
        if not stamps[0][0]:
            return None

        def compute() -> WikiDetailFragments:
            page = wiki_reader.wiki_page(slug)
            if page is None:
                raise _WikiPageNotFound
            _prefetch_wiki_miss_dependencies(stamps, slug)
            return _build_wiki_detail_fragments(
                page, topic_chips=topic_chips, episodes_fold=episodes_fold
            )

        try:
            return _WIKI_DETAIL_CACHE.get_or_compute(
                ("wiki-detail", slug, topic_chips, episodes_fold, stamps),
                compute,
            )
        except _WikiPageNotFound:
            return None

    return memoized(
        f"content.wiki_content.wiki_detail_fragments:{slug}:{topic_chips}:{episodes_fold}",
        read,
    )
