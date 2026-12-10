"""Where retired public addresses that outside sites still link to now live.

The old static site and the podwiki published pages under spellings the
database no longer holds: draft ``tab-N-`` blog prefixes, books under a week
date that later moved, title-only podcast slugs in the imperative
(``build-...``) where the episode's own slug is the gerund (``building-...``),
renamed people, and podwiki guides that never became native pages.  The
detail views consult these rules only after the catalogue misses, so a
published record always wins over any rule here, and every rule answers with
the record's own public path or one reviewed target -- never a guess.

Pattern rules recover the record from the slug itself.  The tables hold the
rest: each row is a retired address the 6 Dec 2026 lost-backlink check
(``target-map-2026-12-06.csv``) found 404ing, with the exact target it was
reviewed to.  A retired address absent from both stays a real 404.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable

from .book_routes import book_public_slug

#: Blog slugs that never got a successor of the same slug.
ARTICLE_ALIASES: dict[str, str] = {
    # The template's first post; nothing replaced it, so the section hub.
    "hello-world": "/blog",
    "ultimate-list-of-20-free-online-courses-on-machine-learning": (
        "/blog/free-machine-learning-courses.html"
    ),
}

#: People slugs that were renamed (to the current slug) or removed (to ``None``,
#: which answers with the people hub).
PERSON_ALIASES: dict[str, str | None] = {
    "andrewp-mcmahon": "andrewmcmahon",
    "haggopdippel": "hagopdippel",
    "tanyawold": "tanyabergerwolf",
    "abouzarabbaspour": None,
    "emilidral": None,
    "sofiiahordiienko": None,
}

PEOPLE_HUB = "/people"

#: Books whose dateless slug has no book page behind it.
BOOK_ALIASES: dict[str, str] = {
    "data-mesh": "/wiki/data-mesh",
}

#: Title-only podcast slugs no pattern recovers, including episodes that now
#: live as event pages.  Keys are the slug after any fused ``sNNeNN-`` prefix,
#: so the flat, fused and podwiki spellings of one episode share a row.
PODCAST_ALIASES: dict[str, str] = {
    "data-centric": "/podcast/s12/e03-data-centric-ai",
    "solo-data-scientist": "/podcast/s05/e04-solopreneur-data-scientist",
    "solopreneurship-for-developers-and-data-professionals": (
        "/podcast/s06/e01-solopreneur-developer-and-data-professional"
    ),
    "tech-mentoring-how-to-find-and-become-a-mentor": (
        "/podcast/s01/e05-mentoring-in-tech-how-to-find-and-become-a-mentor"
    ),
    "from-marketing-to-product-owner-in-search": (
        "/events/199/from-marketing-to-product-owner-in-search"
    ),
    "journey-of-data-generalist-from-bioinformatics-to-freelancing": (
        "/events/151/the-journey-of-a-data-generalist-from-bioinformatics-to"
    ),
    "theme-park-crowd-modeling-to-tesla-full-stack-data-engineering": (
        "/events/428/from-theme-parks-to-tesla-building-data-products-that-work"
    ),
}

#: Podwiki pages (normalized ``/podwiki/<rest>`` without slashes at either end)
#: that never became native pages.  Wiki first: each goes to its Wiki topic page,
#: and to a non-Wiki page only when that page is an exact match (the book of the
#: same name, the episode's event page).  Reviewed from Marketer's proposal
#: (bots-management 011c0cc3) with the wiki-first override of 6 Dec 2026.
PODWIKI_RETIRED_PAGES: dict[str, str] = {
    "guides/machine-learning-zoomcamp": "/wiki/machine-learning",
    "guides/best-data-engineering-course": "/wiki/data-engineering",
    "how-tos/airflow-docker-compose": (
        "/blog/how-to-setup-lightweight-local-version-for-airflow.html"
    ),
    "guides/data-product-manager-role": "/wiki/data-product-manager",
    "wiki/search-rag-and-knowledge-systems": "/wiki/llm-rag-production-roadmap",
    "guides/data-engineering-podcast": "/podcast",
    "guides/data-engineering-course": "/wiki/data-engineering",
    "wiki/ai-agents": "/wiki/agent-engineering",
    "guides/fundamentals-of-data-engineering": "/books/fundamentals-of-data-engineering.html",
    "wiki/rag": "/wiki/llm-rag-production-roadmap",
    "wiki/data-engineering-courses": "/wiki/data-engineering",
    "guides/mlops-courses": "/wiki/mlops",
    "wiki/career-transition": "/wiki/career-transitions-in-data",
    "guides/interpretable-machine-learning": "/books/interpretable-machine-learning.html",
    "guides/data-scientist": "/wiki/data-science-careers",
    "wiki/data-observability": "/wiki/data-observability-for-data-engineering",
    "guides/mlops-frameworks": "/wiki/mlops-tools",
    "guides/free-data-engineering-course": "/wiki/data-engineering",
    "guides/airflow": "/wiki/apache-airflow",
    "guides/analytics-engineer": "/wiki/analytics-engineering",
}

#: Documentation pages (``doc_path`` under ``/docs/`` without slashes at either
#: end) that DataTalksClub/docs retired.  The Course Management Platform guide
#: was merged into the Zoomcamp Logistics pages on 9 Dec 2026, once the
#: platform became the course pages of this site.  A synced page at the same
#: path always wins; a row only answers once the page is gone.
DOCS_RETIRED_PAGES: dict[str, str] = {
    "courses/course-management-platform": "/docs/courses/zoomcamp-logistics/",
    "courses/course-management-platform/homework": (
        "/docs/courses/zoomcamp-logistics/homework/#how-to-submit"
    ),
    "courses/course-management-platform/projects": (
        "/docs/courses/zoomcamp-logistics/project/#how-to-submit"
    ),
    "courses/course-management-platform/peer-review": (
        "/docs/courses/zoomcamp-logistics/peer-review/#how-to-review"
    ),
    "courses/course-management-platform/leaderboard": (
        "/docs/courses/zoomcamp-logistics/leaderboard/#where-to-find-it"
    ),
    "courses/course-management-platform/dashboard": (
        "/docs/courses/zoomcamp-logistics/leaderboard/#cohort-dashboard"
    ),
    "courses/course-management-platform/learning-in-public": (
        "/docs/courses/zoomcamp-logistics/learning-in-public/"
    ),
    "courses/course-management-platform/contributing": "/docs/courses/zoomcamp-logistics/",
}


def docs_retired_target(doc_path: str) -> str | None:
    """The page a retired documentation path now lives at, or ``None``."""

    return DOCS_RETIRED_PAGES.get(doc_path.strip("/"))


#: The CMS draft prefix (``tab-1-``) some blog links were shared with.
_DRAFT_TAB_PREFIX = re.compile(r"tab-[0-9]+-(?P<slug>.+)\Z")

#: A trailing edition qualifier (``---second-edition``) a book's page dropped.
_EDITION_SUFFIX = re.compile(r"-+(?:[a-z]+|[0-9]+(?:st|nd|rd|th))-edition\Z")


def article_target(slug: str, published: Callable[[str], str | None]) -> str | None:
    """The address a retired blog slug now lives at, or ``None``.

    ``published`` maps a slug to its article's public path when the catalogue
    holds it.  A ``tab-N-`` draft prefix is dropped first, so the draft link and
    the post's own retired slug resolve the same way, in one hop.
    """

    draft = _DRAFT_TAB_PREFIX.fullmatch(slug)
    if draft is not None:
        slug = draft["slug"]
        found = published(slug)
        if found is not None:
            return found
    return ARTICLE_ALIASES.get(slug)


def person_target(slug: str, published: Callable[[str], str | None]) -> str | None:
    """The address a retired people slug now lives at, or ``None``."""

    if slug not in PERSON_ALIASES:
        return None
    successor = PERSON_ALIASES[slug]
    if successor is None:
        return PEOPLE_HUB
    return published(successor)


def book_public_slug_candidates(source_slug: str) -> tuple[str, ...]:
    """Dateless slugs a retired dated book address may name, most literal first.

    The week date is dropped (a book's date was sometimes corrected after it was
    linked), then the punctuation the slugger once kept (``spark,-delta``) and a
    trailing edition qualifier.
    """

    tail = book_public_slug(source_slug)
    candidates = [tail]
    cleaned = re.sub(r"-{2,}", "-", tail.replace(",", ""))
    candidates.append(cleaned)
    candidates.append(_EDITION_SUFFIX.sub("", cleaned))
    return tuple(dict.fromkeys(candidate for candidate in candidates if candidate))


def book_target(source_slug: str, published_at: Callable[[str], str | None]) -> str | None:
    """The address a retired dated book slug now lives at, or ``None``.

    ``published_at`` maps a ``/books/<slug>.html`` path to the public path of the
    book the catalogue publishes there.
    """

    candidates = book_public_slug_candidates(source_slug)
    for candidate in candidates:
        found = published_at(f"/books/{candidate}.html")
        if found is not None:
            return found
    for candidate in candidates:
        alias = BOOK_ALIASES.get(candidate)
        if alias is not None:
            return alias
    return None


def _stem(token: str) -> str:
    """``building``/``build`` and ``scaling``/``scale`` share one stem."""

    if token.endswith("ing") and len(token) > 5:
        token = token[:-3]
    return token.removesuffix("e")


def _stemmed(slug: str) -> str:
    return "-".join(_stem(token) for token in slug.split("-"))


def podcast_title_target(slug: str, episode_paths: Iterable[str]) -> str | None:
    """The one episode whose slug is ``slug`` with its verbs in another form.

    The old site linked some episodes by an imperative title
    (``build-and-scale-...``) while the episode's slug is the gerund
    (``building-and-scaling-...``).  Only a single match counts: two episodes
    that stem alike are ambiguous and stay a 404.
    """

    wanted = _stemmed(slug)
    matches = [
        path
        for path in episode_paths
        if _stemmed(path.rsplit("/", 1)[-1].split("-", 1)[-1]) == wanted
    ]
    return matches[0] if len(matches) == 1 else None
