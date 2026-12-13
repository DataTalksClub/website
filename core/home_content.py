"""Editorial composition for the redesigned public homepage."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from content import wiki_reader
from core.graph_layout import GraphLayout, GraphPoint, ring_layouts
from courses.services.course_catalog_cards import (
    CatalogCard,
    course_catalog_cards,
    course_family_cards,
    split_courses_by_status,
)
from courses.services.public_course_catalog import (
    cohort_recency_key,
    distinct_project_counts,
    latest_visible_cohort_per_family,
    visible_cohorts,
)

logger = logging.getLogger(__name__)

# Family slug prefix and catalogue title.  The cards used to carry a third value, a
# short uppercase category pill ("Data Engineering", "LLMs", ...); the owner removed
# that pill from the catalogue cards, and nothing else read the value.
#
# This table is presentation only.  The database decides which families exist and what
# they are called; all this decides is the order they are shown in.  A family the
# database holds and this table does not still renders, labelled with its own
# ``Course.title`` and placed after the listed ones.
COURSE_FAMILIES: tuple[tuple[str, str], ...] = (
    ("ai-dev-tools-zoomcamp", "AI Dev Tools Zoomcamp"),
    ("de-zoomcamp", "Data Engineering Zoomcamp"),
    ("llm-zoomcamp", "LLM Zoomcamp"),
    ("ml-zoomcamp", "Machine Learning Zoomcamp"),
    ("mlops-zoomcamp", "MLOps Zoomcamp"),
    ("sma-zoomcamp", "Stock Markets Analytics Zoomcamp"),
)

# The wiki hub the graph is drawn around, and the direct relations it is drawn to.  Every
# slug is validated against the published wiki so a source change fails loudly instead of
# rendering an edge that does not exist.
WIKI_GRAPH_HUB = "mlops"
WIKI_GRAPH_SPOKES = (
    "feature-stores",
    "model-monitoring",
    "mlops-tools",
    "model-registry",
    "experiment-tracking",
    "ml-platforms",
    "dataops",
    "mlops-roadmap",
)

# The homepage draws the hub and its spokes as one SVG per width; the ring
# geometry it draws them on is shared with /wiki/graph and lives in
# `core.graph_layout`.  What is decided here is only which topics are drawn.

WIKI_TOPICS = (
    "retrieval-augmented-generation",
    "mlops",
    "data-engineering",
    "vector-databases",
    "feature-stores",
    "experimentation",
)


@dataclass(frozen=True, slots=True)
class CatalogCourse:
    """One zoomcamp family, represented by its most recent visible cohort.

    Every value here is a database fact: ``title`` is the family's own
    ``Course.title``, ``cohort_title`` and ``start_date`` come from the selected
    ``Cohort``, and ``public_path`` is that cohort's canonical course route.  Editorial
    copy the database has no field for stays in the page-owned constants above.
    """

    family: str
    slug: str
    title: str
    public_path: str
    cohort_label: str
    homework_count: int
    project_count: int
    module_count: int = 0
    cohort_title: str = ""
    start_date: date | None = None
    #: How the cohort is delivered, its one-sentence summary, and what it
    #: promises you will build -- the cohort's own rows, empty when it has not
    #: been given any. The panel omits what is empty rather than substituting
    #: copy from somewhere else.
    delivery_format: str = ""
    promo_summary: str = ""
    build_items: tuple[str, ...] = ()
    #: The cohort an editor chose for the homepage's featured panel.
    featured: bool = False
    #: What a visitor can do with the family right now -- the ``/courses``
    #: catalogue's own ``CatalogCard.kind`` -- and the short line the homepage
    #: card says it in.  Both are empty when the state could not be read.
    state: str = ""
    state_label: str = ""
    #: The state that line actually prints -- ``open``, ``running``, ``self_paced`` or
    #: ``finished`` -- which is what the band is ordered and coloured by.  It can differ
    #: from ``state``: see :func:`course_display_state`.
    display_state: str = ""
    #: The ``/courses`` card's facts line (level, weeks, format): only what the
    #: family's records hold, so it may be shorter than three or empty.
    facts: tuple[str, ...] = ()
    #: The family's own page, which is where ``/courses`` sends every card.  It
    #: offers the registration the state line names, whichever edition that is.
    family_path: str = ""

    @property
    def start_display(self) -> str:
        """The start date the way the design writes it, or nothing when unknown."""

        if self.start_date is None:
            return ""
        return _date_display(self.start_date)


@dataclass(frozen=True, slots=True)
class WikiTopic:
    slug: str
    title: str
    summary: str
    public_path: str


@dataclass(frozen=True, slots=True)
class WikiGraph:
    hub: WikiTopic
    spokes: tuple[WikiTopic, ...]
    layouts: tuple[GraphLayout, ...]
    connections: int


def _catalog_order(family: str) -> tuple[int, str]:
    """Sort listed families in their reviewed order and unlisted ones after them."""

    for index, (listed, _title) in enumerate(COURSE_FAMILIES):
        if listed == family:
            return (index, family)
    return (len(COURSE_FAMILIES), family)


def _date_display(value: date) -> str:
    """One date format for the whole course band: ``January 11, 2027``."""

    return f"{value:%B} {value.day}, {value:%Y}"


# The band's reading order, by the state each card prints: what you can register for,
# then what is running now, then self-paced families, then finished ones.
_DISPLAY_STATE_ORDER = {"open": 0, "running": 1, "self_paced": 2, "finished": 3}


def course_display_state(card: CatalogCard, today: date) -> tuple[str, str]:
    """A family's catalogue state as a homepage card prints it: ``(tier, words)``.

    The state itself is ``CatalogCard.kind``, the reading ``/courses`` orders its
    catalogue by; this words it in the few words a card has room for, and names the
    tier those words belong to.  A date is printed when the cohort holds one and left
    out when it does not -- never estimated.

    ``kind == "active"`` means "not flagged finished and not open for registration",
    which is wider than "running": the flag is set by hand upstream, and a cohort can
    be listed before it starts.  So the dates the card would print are checked against
    today first, the way the family page reads its own editions
    (``courses.course_page_content.family_edition_rows``): an end date already behind
    us is finished, a start date still ahead is a start, and only what is left is
    running.  Otherwise the card would say "Running now" over an end date in the past.
    The tier follows the words, so such a card is also ordered as what it says.
    """

    cohort = card.cohort
    finished = ("finished", "Finished \u00b7 materials open")
    if card.kind == "self_paced":
        return "self_paced", "Self-paced"
    if card.kind == "open_undated":
        return "open", "Next cohort: register now"
    if card.kind == "open_dated" and cohort.start_date:
        return "open", f"Starts {_date_display(cohort.start_date)}"
    if card.kind == "active":
        if cohort.end_date and cohort.end_date < today:
            return finished
        if cohort.start_date and cohort.start_date > today:
            return "open", f"Starts {_date_display(cohort.start_date)}"
        if cohort.end_date:
            return "running", f"Running now \u00b7 ends {_date_display(cohort.end_date)}"
        return "running", "Running now"
    return finished


def _family_states(cohorts: list[Any]) -> dict[str, CatalogCard]:
    """Each visible family's ``/courses`` catalogue card, keyed by family slug.

    Built by the catalogue's own functions from cohorts already in memory, at the cost
    of two queries however many families there are (every family's campaigns, and which
    families publish modules).  A failed read yields no states at all: the cards then
    render without their state and facts lines rather than taking the homepage down.
    """

    if not cohorts:
        return {}
    try:
        course_groups = split_courses_by_status(
            cohorts,
            timezone.now(),
            include_assignments=False,
        )
        cards = course_catalog_cards(
            course_family_cards(course_groups),
            family_order=_catalog_order,
        )
    except DatabaseError:
        logger.warning("Course state read failed; rendering the catalogue without states.")
        return {}
    return {str(card.family.slug): card for card in cards}


def _family_path(family_slug: str) -> str:
    try:
        return reverse("course_family", args=[family_slug])
    except NoReverseMatch:
        return ""


def course_catalog() -> tuple[CatalogCourse, ...]:
    """Return one card per visible course family, showing its newest visible cohort.

    The database owns which families exist, so a family it holds and ``COURSE_FAMILIES``
    does not still renders.  Nothing here raises: an empty, partial or unreachable
    database yields a shorter catalogue or none at all, and the homepage renders its
    empty state instead of a 500.

    The cohort-specific values (``public_path``, the counts, the featured panel's copy)
    describe the family's newest visible cohort.  ``state``, ``state_label``, ``facts``
    and ``family_path`` describe the family as ``/courses`` does, whose representative
    edition is the one a visitor can act on -- a running cohort ahead of a newer one
    that is only announced -- so the two can name different editions.
    """

    cohorts = visible_cohorts()
    states = _family_states(cohorts)
    today = timezone.localdate()
    collapsed: dict[str, Any] = {}
    for family_slug, cohort in latest_visible_cohort_per_family(cohorts=cohorts).items():
        current = collapsed.get(family_slug)
        if current is None or cohort_recency_key(cohort) > cohort_recency_key(current):
            collapsed[family_slug] = cohort

    try:
        project_counts = distinct_project_counts(c.pk for c in collapsed.values())
    except DatabaseError:
        logger.warning("Project count read failed; rendering the catalogue without them.")
        project_counts = {}
    catalog: list[CatalogCourse] = []
    for family in sorted(collapsed, key=_catalog_order):
        cohort = collapsed[family]
        try:
            public_path = reverse("cohort", args=[cohort.course.slug, cohort.identifier])
        except NoReverseMatch:
            continue
        state_card = states.get(family)
        display_state, state_label = (
            course_display_state(state_card, today) if state_card else ("", "")
        )
        catalog.append(
            CatalogCourse(
                family=family,
                slug=str(cohort.slug),
                title=str(cohort.course.title),
                public_path=public_path,
                cohort_label=f"{cohort.year} cohort",
                homework_count=int(cohort.homework_count),
                project_count=project_counts.get(cohort.pk, 0),
                module_count=int(getattr(cohort, "module_count", 0) or 0),
                cohort_title=str(cohort.title),
                start_date=cohort.start_date,
                delivery_format=str(cohort.delivery_format),
                promo_summary=str(cohort.promo_summary or cohort.course.outcome or ""),
                # ``visible_course_list_queryset`` prefetches ``build_items`` in
                # position order, so reading the cached relation costs no extra
                # query per family.  Calling ``order_by`` here would bypass the
                # prefetch cache and reintroduce one query per family (N+1).
                build_items=tuple(item.text for item in cohort.build_items.all()),
                featured=bool(cohort.featured),
                state=state_card.kind if state_card else "",
                state_label=state_label,
                display_state=display_state,
                facts=state_card.facts if state_card else (),
                family_path=_family_path(family),
            )
        )
    return tuple(catalog)


def course_band(
    catalog: tuple[CatalogCourse, ...],
    featured: CatalogCourse | None,
) -> tuple[CatalogCourse, ...]:
    """The homepage band's cards: every family but the featured one, in catalogue order.

    The featured cohort has its own panel above the cards.  The rest are ordered by
    the state each card prints (``display_state``) -- what you can register for, then
    what is running now, then self-paced families, then finished ones -- and within a
    tier by the reviewed family order.  That is the ``/courses`` reading order applied
    to the printed words rather than to ``CatalogCard.kind``, so a cohort whose end
    date has passed without anyone flagging it finished sorts with the finished ones.
    A family whose state could not be read goes last.
    """

    return tuple(
        sorted(
            (entry for entry in catalog if entry is not featured),
            key=lambda entry: (
                _DISPLAY_STATE_ORDER.get(entry.display_state, len(_DISPLAY_STATE_ORDER)),
                _catalog_order(entry.family),
            ),
        )
    )


def featured_course(catalog: tuple[CatalogCourse, ...]) -> CatalogCourse | None:
    """Return the cohort an editor flagged ``featured``, or ``None``.

    The featured panel is an editorial choice stored on ``Cohort.featured``, not a rule
    derived from dates or a family named in code: a hardcoded family kept advertising
    its cohort as "New cohort" long after it had started.  No flag, no panel.
    """

    return next((entry for entry in catalog if entry.featured), None)


_SPELLED = (
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
)


def spelled_count(value: int) -> str:
    """Spell a small count the way the design writes it, and fall back to digits."""

    if 0 <= value < len(_SPELLED):
        return _SPELLED[value]
    return str(value)


_BERLIN_TZ = ZoneInfo("Europe/Berlin")


def event_time_display(starts_at: str) -> str:
    """Render an event start the way the design writes it: weekday, date, then time.

    The shared ``display_time`` on the event record is what the events hub and the
    event pages render; the homepage wants the weekday too, so it formats its own
    without changing those surfaces.
    """

    local = datetime.fromisoformat(starts_at).astimezone(_BERLIN_TZ)
    return f"{local:%a}, {local:%b} {local.day}, {local:%Y} \u00b7 {local:%H:%M %Z}"


# A comfortable prose reading pace; the design shows the result as "N min read".
READING_WORDS_PER_MINUTE = 200


def reading_minutes(article: dict[str, Any]) -> int:
    """Estimate an article's reading time from its own published text blocks."""

    words = 0
    for block in article.get("blocks", ()):
        for key in ("text", "caption", "quote"):
            value = block.get(key)
            if isinstance(value, str):
                words += len(value.split())
    return max(1, round(words / READING_WORDS_PER_MINUTE))


def published_display(value: str) -> str:
    """Render a published ``YYYY-MM-DD`` publication date the way the design shows it."""

    published = date.fromisoformat(value)
    return f"{published:%b} {published.day}, {published:%Y}"


def article_dateline(article: dict[str, Any]) -> str:
    """The homepage article card's opening line: ``Jul 28, 2026 · 12 min read``.

    The /blog rail carries the date; the homepage card has no rail, so it opens
    with the line the rail would have carried, like its podcast neighbour.
    """

    read = f"{reading_minutes(article)} min read"
    published = article.get("published")
    if isinstance(published, str) and published:
        return f"{published_display(published[:10])} \u00b7 {read}"
    return read


def _wiki_pages() -> dict[str, dict[str, Any]]:
    return {str(page["slug"]): page for page in wiki_reader.wiki_pages()}


def _wiki_topic(pages: dict[str, dict[str, Any]], slug: str) -> WikiTopic | None:
    """The topic for ``slug``, or ``None`` when the wiki does not publish it.

    The homepage names the topics it would like to show, but the wiki decides
    which pages exist. A page the wiki has not published (an un-ingested
    database publishes none at all) drops its card rather than taking the
    homepage down with it.
    """

    page = pages.get(slug)
    if page is None:
        return None
    return WikiTopic(
        slug=slug,
        title=str(page["title"]),
        summary=str(page["summary"]),
        public_path=str(page["public_path"]),
    )


def wiki_topics() -> tuple[WikiTopic, ...]:
    pages = _wiki_pages()
    topics = (_wiki_topic(pages, slug) for slug in WIKI_TOPICS)
    return tuple(topic for topic in topics if topic is not None)


def wiki_graph() -> WikiGraph | None:
    """Draw the hub and its real wiki relations, never an invented edge.

    ``None`` when the wiki does not publish the hub, so the homepage simply
    draws no graph. A published hub that does not link to a named spoke is a
    different matter -- the graph would be drawing an edge that does not exist
    -- and still fails loudly.
    """

    pages = _wiki_pages()
    hub_page = pages.get(WIKI_GRAPH_HUB)
    hub = _wiki_topic(pages, WIKI_GRAPH_HUB)
    if hub_page is None or hub is None:
        return None
    related = {
        str(relation["href"]) for relation in hub_page["relations"] if relation["type"] == "wiki"
    }
    spokes: list[WikiTopic] = []
    for slug in WIKI_GRAPH_SPOKES:
        topic = _wiki_topic(pages, slug)
        if topic is None:
            continue
        if topic.public_path not in related:
            raise ImproperlyConfigured(f"{WIKI_GRAPH_HUB} does not link to {slug}.")
        spokes.append(topic)
    return WikiGraph(
        hub=hub,
        spokes=tuple(spokes),
        layouts=ring_layouts(
            GraphPoint(title=hub.title, url=hub.public_path),
            tuple(GraphPoint(title=topic.title, url=topic.public_path) for topic in spokes),
        ),
        connections=len(related),
    )
