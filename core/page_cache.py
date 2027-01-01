"""Anonymous-only full-page cache for public Django responses.

The catalogue readers (``content.catalogue``), the event service
(``events.queries``) and the chrome readers already collapse their repeated
work inside one request (``core.request_cache``), but every anonymous request
still pays the same stamp aggregates, small row reads and template render as
the previous one: on the production link each of those database round trips
costs several milliseconds, so a warm ``/blog`` still spends ~100 ms
server-side and the heavier anonymous pages (``/``, ``/about``, large podcast
episodes) stay over their budgets.

This module is the cross-request layer the intake requires: the first
anonymous ``GET`` of a public page renders normally and stores the bytes in
the Django cache; later anonymous ``GET``s of the same path and allowlisted
query are served with zero database queries and no template render.  The
entry key carries no content stamp at all, so a hit provably costs no round
trip.

Freshness comes from two bounds, documented here because the shape is
deliberate:

* any database write bumps an invalidation generation that is stored next to
  the pages themselves (see below), so the next anonymous request after a
  content sync, an event import, an admin edit or a settings change
  re-renders instead of serving the previous bytes — on every worker and in
  the worker container alike, because they all reach the same backend.  Event
  and course writes bump only their content family's generation
  (``FAMILIES``), so pages that never read that family (``VIEW_FAMILIES``,
  e.g. podcast transcripts) keep serving; every other write bumps the global
  generation that all pages carry;
* every entry also carries a TTL, which is only the backstop for a backend
  that missed the generation bump.

  Stale-while-refresh at origin (intake 60469e10): when an entry's token,
  count mark or dependency moved but the entry is younger than
  ``STALE_WHILE_REFRESH_SECONDS`` (10 minutes, stated here and pinned by a
  test), the stored bytes are still served — labelled ``STALE`` instead of a
  synchronous render — and one re-render is queued for the worker container
  (``core.public_page_refresh`` drains the queue; single-flight per page via
  ``cache.add``).  The next request after the worker's re-render is a fresh
  hit.  Pages whose bytes decide the visitor's next action or branch on a
  moment in time (``STALE_SYNC_ONLY_VIEWS``) never serve stale and keep
  rendering synchronously.

The backend is a shared cross-worker cache (``CACHES["anonymous_pages"]`` —
fail-open Redis when ``CACHE_REDIS_URL`` is configured in production, falling
back to the shared database cache for local development and tests), not
process-local memory: production gunicorn recycles workers (``max_requests``),
and a process-local cache turned every recycle into a fresh cold render of
whichever page each new worker was first asked for — measured at 0.9-2.9 s per
render and the dominant part of real-traffic p95.  A hit now costs one shared
cache lookup (page entry, generation token and count mark in one ``get_many``)
and no template render; the read path fails open to a normal render on any
backend error.

The invalidation receiver is intentionally global (``post_save`` /
``post_delete`` with no sender): a curated model list would silently go stale
whenever a new content-owned model is added, while over-invalidation only
costs a re-render and this site's write traffic is tiny next to its anonymous
reads.  Serving a public page performs no writes (the warm query budgets pin
read-only renders), so ordinary anonymous traffic never churns the cache.
The bump runs in ``transaction.on_commit``, so a write that rolls back never
orphanes the stored pages and a late commit orphans them exactly when it
becomes visible.

What is never cached, by construction:

* anything but an anonymous ``GET`` of an explicitly listed public view with
  an allowlisted (or empty) query string — the same query grammar
  ``core.cache_policy`` reviews for shareability;
* any response for a credential-bearing request (authenticated user, session
  or CSRF cookie, authorization-style header, unknown cookie) or a private
  surface — those bypass lookup and store alike, and the outer
  ``ResponsePolicyMiddleware`` still forces ``private, no-store`` on them;
* anything but a ``200`` ``text/html`` ``HttpResponse`` without cookies.

``Vary: Cookie`` handling needs no code here: the stored entry predates the
outer ``SessionMiddleware`` response pass, which adds the ``Vary`` header to
served hits exactly as it does to fresh renders.
"""

from __future__ import annotations

import hashlib
import logging
import time
import uuid
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from urllib.parse import unquote_plus

from django.conf import settings
from django.core.cache import caches
from django.http import HttpRequest, HttpResponse

from core.cache_policy import (
    PUBLIC_CACHE_VARY_FIELDS,
    QUERY_ALLOWLISTS,
    cache_control_directives,
    cache_vary_fields,
    request_query_keys,
)
from core.robots import KEEP_NOINDEX_ATTR

logger = logging.getLogger(__name__)

#: How long a stored anonymous page may be served, in seconds.  Correctness
#: does not rest on this bound — the shared generation bump orphans pages as
#: soon as their invalidating write commits — so the TTL only caps the damage
#: of a backend that somehow missed a bump.  One hour keeps that worst case
#: tolerable while making TTL-driven re-renders rare enough that real traffic
#: is served mostly from stored pages.
PAGE_CACHE_TTL_SECONDS = 3600

#: Content-only pages (``RELEASE_STABLE_VIEWS``) are kept for a day: they are
#: the long tail a crawler meets a few times a day, every content write still
#: orphans them at once through the generation, and a new release re-renders
#: them in the boot warm-up (intake a76a3764).
RELEASE_STABLE_PAGE_TTL_SECONDS = 24 * 3600

#: The shared generation entry lives twice as long as the longest page so a
#: quiet site never expires its generation while pages are still valid.
_GENERATION_TTL_SECONDS = 2 * RELEASE_STABLE_PAGE_TTL_SECONDS

#: Code-owned key version.  Bump when the stored entry shape changes, or when a
#: Python-only change alters public markup (keys are scoped by the render
#: fingerprint, not the release; see ``_key_scope``), so older entries stop
#: matching.
PAGE_CACHE_KEY_VERSION = 6

#: Largest body kept.  The biggest public page is a few hundred kilobytes;
#: anything larger re-renders rather than risking cache-memory pressure.
PAGE_CACHE_MAX_BODY_BYTES = 2 * 1024 * 1024

_CACHE_KEY_PREFIX = "anon-page"
# Control keys MUST sort alphabetically after every page entry key
# (``anon-page:v<N>:...``): Django's ``DatabaseCache._cull()`` evicts the
# lowest ``1/CULL_FREQUENCY`` of rows ordered by ``cache_key``, so a
# generation key sorting before ``v`` is the very first row deleted on any
# cull — instantly orphaning every remaining cached page.
_GENERATION_KEY = f"{_CACHE_KEY_PREFIX}:zzz-generation"

#: The cache table this module uses; the name is duplicated by the migration
#: that creates it (core.migrations.0011) and pinned together by a test.
PAGE_CACHE_TABLE = "django_anonymous_page_cache"

#: Views whose anonymous ``GET`` responses may be stored and served.  This is
#: deliberately explicit rather than "every shareable registry class": feeds,
#: sitemaps, file assets and permanent redirects stay out of the page cache
#: (they are either tiny, non-HTML, or owned by the edge), and any view added
#: later is uncached until it is reviewed into this set.  The anonymous
#: ``/`` branch (public home) is covered by ``core.views.home``; the
#: authenticated branch never reaches lookup or store because its requests
#: are credential-bearing.
#: One learner's score breakdown is deliberately *not* stored (intake
#: 2a615bbd): a harvester requests 87% of these URLs once, so 99.7% of stored
#: pages were never read.  Its anonymous traffic is capped route-wide in
#: ``core.anonymous_rate_limit`` instead.
BREAKDOWN_VIEW_PATH = "courses.views.course_leaderboard.leaderboard_score_breakdown_view"
HOME_VIEW_PATH = "core.views.home"
FEED_VIEW_PATH = "content.feeds.site_feed"
SECTION_SITEMAP_VIEW_PATH = "content.public_views.section_sitemap"
ACADEMY_SITEMAP_VIEW_PATH = "academy.views.sitemap"

SITE_PROJECT_GALLERY_VIEW = "courses.views.site_project_gallery.site_project_gallery_view"


CACHEABLE_VIEWS = frozenset(
    {
        HOME_VIEW_PATH,
        "accounts.views.downloads.downloads_index",
        "accounts.views.downloads.download_detail",
        "core.views.sponsors",
        "core.views.tour",
        "content.public_views.collection_hub",
        "content.public_views.events",
        "content.public_views.events_past",
        "content.public_views.event_series_detail",
        "content.public_views.event_detail",
        "content.public_views.event_detail_without_slug",
        "content.public_views.podcast_hub",
        "content.public_views.article_detail",
        "content.public_views.book_detail",
        "content.public_views.person_detail",
        "content.public_views.podcast_detail",
        "content.public_views.podcast_transcript",
        "content.public_views.wiki_hub",
        "content.public_views.wiki_detail",
        "content.public_views.wiki_search",
        "content.public_views.wiki_graph",
        "content.public_views.wiki_special",
        "content.review_views.docs_home",
        "content.review_views.docs_page",
        "content.review_views.faq_home",
        "content.review_views.course_faq",
        "content.review_views.course_faq_module",
        "content.review_views.slack",
        "courses.views.course_list.course_list",
        SITE_PROJECT_GALLERY_VIEW,
        # One assignment's submission list (intake 8885c3d4): the anonymous
        # render has no vote form, CSRF token or viewer flag; its rows are kept
        # on the project's version (PAGE_DEPENDENCIES_ATTR), which a vote,
        # submission or review replaces.
        "courses.views.site_project_gallery.project_gallery_view",
        "courses.views.course.course_family_view",
        "courses.views.course.course_view",
        "courses.views.shared_course.shared_lesson_view",
        "courses.views.shared_course.shared_module_view",
        "courses.views.module_homework.module_homework_view",
        # A cohort homework page's anonymous render (intake 2a615bbd): the
        # questions without the answer key, the same for every visitor and
        # never a CSRF form.  Signed-in readers and POSTs are credentialed or
        # private and never reach lookup; ``?homework_view=`` is in no query
        # grammar, so it bypasses.  The deadline notice is time-dependent:
        # the view caps the entry's lifetime at the deadline (PAGE_TTL_CAP_ATTR).
        "courses.views.homework.homework_view",
        # A scored homework's statistics (intake 5dc7f3e2): the anonymous
        # render shows no answer key and is the same for every visitor; the
        # view keys it on the statistics cache's generation
        # (PAGE_DEPENDENCIES_ATTR), which rescoring replaces.
        "courses.views.homework_statistics.homework_statistics",
        # A completed project's score statistics (intake 14588913): the same
        # for every anonymous visitor, keyed on the statistics cache's
        # generation (PAGE_DEPENDENCIES_ATTR).
        "courses.views.project_statistics.project_statistics",
        "courses.views.wrapped.wrapped_view",
        "courses.views.registration.registration_providers_fragment_view",
        # Scores live in private learner rows that never bump the generation;
        # courses.views.course_leaderboard_data.invalidate_leaderboard_cache
        # drops the cohort's stored pages instead (intake 633ca85c).  Only the
        # canonical path is stored: ``?page=`` is in no query grammar.
        "courses.views.course_leaderboard.leaderboard_view",
        # Public GETs that reached the origin cold every time (intake
        # 9da950e8): the Academy pages (the edge keeps them only for clean
        # anonymous requests), the FAQ JSON exports and the sitemap sections.
        # Their bytes are the same for every anonymous visitor; JSON and XML
        # bodies are storable for exactly these (STORABLE_CONTENT_TYPES).
        "academy.views.page",
        "content.review_views.faq_courses_json",
        "content.review_views.faq_course_json",
        SECTION_SITEMAP_VIEW_PATH,
        # The Academy sitemap bypassed on every crawler hit (~135 ms of view
        # time, a SyncedDocument scan each).  Its bytes are the same for every
        # anonymous visitor and change only with a content sync.
        ACADEMY_SITEMAP_VIEW_PATH,
        # The Atom feed rendered ten full article bodies (Markdown and the
        # sanitizer) on every request, ~360 ms of CPU (intake 3d5da444).  Its
        # bytes are the same for every reader and change only with an article.
        FEED_VIEW_PATH,
    }
)

#: Public views (a shareable class in ``core.cache_policy.ROUTE_CACHE_CLASSES``)
#: that are deliberately *not* in ``CACHEABLE_VIEWS``, each with the reason an
#: anonymous request to it may bypass the page cache (intake 9da950e8).  A new
#: shareable view must join one of the two: ``core/tests/
#: test_anonymous_bypass_allowlist.py`` fails otherwise, so a public page that
#: renders cold for every anonymous visitor is a reviewed decision.
ANONYMOUS_BYPASS_ALLOWED: dict[str, str] = {
    # Files, images and redirects: not HTML pages, served from the edge or the
    # object store; the page cache keeps rendered pages only.
    "academy.views.overview_pdf": "PDF file with its own ETag/304",
    "content.download_views.worksheet_pdf": "PDF file drawn per request, edge-cached",
    "content.public_views.person_social_image": "image redirect/bytes, edge-cached",
    "content.public_views.podcast_episode_picture": "image bytes, edge-cached",
    "content.social_images.views.social_redirect": "image redirect, edge-cached",
    "surveys.views.tree_file": "respondent's picture or PDF file",
    "content.public_views.book_dated_redirect": "permanent redirect, never a 200 page",
    "content.public_views.podcast_transcript_text": "plain-text transcript file",
    # Catalog links are built from the request host, which the page-cache key
    # does not carry. Registration availability also changes at event start.
    "community_base.catalog.views.guide": "host-specific links and current availability",
    "community_base.catalog.views.llms": "host-specific links; no database read",
    "community_base.catalog.views.view": "host-specific public and registration URLs",
    # Feeds and machine documents with their own short edge cache.
    "core.views.sitemap": "sitemap index, edge-cached (public partition)",
    "content.public_views.wiki_sitemap": "XML sitemap, edge-cached",
    "content.public_views.wiki_feed": "RSS feed, edge-cached",
    "content.public_views.wiki_graph_json": "JSON graph for the wiki page script, edge-cached",
    "content.public_views.wiki_search_json": "per-query search results (?q=)",
    "content.public_views.wiki_robots": "robots.txt variant, tiny",
    "core.views.robots": "robots.txt, tiny and edge-cached (a76a3764)",
    "core.views.indexnow_key": "IndexNow key file, tiny",
    # Per-visitor or live fragments.
    "content.public_views.event_banner": "live event banner fragment, short edge cache",
    "content.public_views.event_registration_count": "live registration count fragment",
    "accounts.views.downloads.download_providers_fragment": (
        "social sign-in buttons fragment for /resources/<slug>; short edge cache of its own, "
        "private when no provider is configured"
    ),
    # Pages whose render carries a CSRF form (never storable) or is owned
    # elsewhere; cheap, low-traffic templates.
    "core.views.newsletter": "newsletter form with a CSRF token",
    "content.legal_views.impressum": "static legal page, edge-cached, a few requests a day",
    "content.legal_views.privacy": "static legal page, edge-cached, a few requests a day",
    "content.legal_views.terms": "static legal page, edge-cached, a few requests a day",
    "core.views.community_badge": "template-only badge page, no database read, edge-cached",
    "core.consulting.consulting": "one synced row read through the catalogue's in-process cache",
    "core.mlops_scan.mlops_maturity_scan": (
        "template-only client-side scan page, no database read, edge-cached"
    ),
    "core.agent_eval_finder.agent_eval_tool_finder": (
        "one synced row read through the catalogue's in-process cache, edge-cached"
    ),
    "core.tools_views.parquet_viewer": (
        "template-only browser Parquet viewer page, no database read, edge-cached"
    ),
    "content.review_views.welcome": (
        "template-only new-member page, no database read, edge-cached (intake 10fa7906)"
    ),
}

#: Response types the page cache may keep.  Only the explicitly listed views
#: above ever reach store, so a JSON or XML body is kept only for a view that
#: was reviewed into ``CACHEABLE_VIEWS``.
STORABLE_CONTENT_TYPES = (
    "text/html",
    "application/json",
    "application/xml",
    "application/atom+xml",
)


def _backend() -> Any:
    """The shared cache backend that stores pages and the generation."""

    return caches["anonymous_pages"]


def _enabled() -> bool:
    """Whether the page cache takes part in this request at all."""

    return bool(getattr(settings, "ANONYMOUS_PAGE_CACHE_ENABLED", False))


#: Request-memo key for the generation tokens (``core.request_cache``).
_GENERATION_MEMO_KEY = ("core.page_cache", "generation")


#: Content families with their own invalidation generation (intake ba090043).
#: A committed write to a model of one family orphans only the pages that read
#: that family (``VIEW_FAMILIES``); every other non-private write still bumps
#: the global generation, which every page carries.  On 9 Dec 2026 a single
#: global token meant that, for example, an event edit re-rendered every
#: podcast transcript, so most transcript and event requests missed.
EVENTS_FAMILY = "events"
#: Course families and their cohorts: the only course rows the event pages read
#: (an event's cohort chip).  Split from the rest of the course data so a
#: lesson, homework or announcement edit leaves event pages alone.
COURSE_CATALOGUE_FAMILY = "course-catalogue"
#: Every other course, curriculum and coursework row.
COURSES_FAMILY = "courses"
#: Documentation and wiki pages (``cb_knowledge_base``) and the wiki's synced
#: singletons (graph, search corpus, assets, course archive).  On 9 Dec 2026
#: one docs push re-saved ~110 pages and, with no family, each save orphaned
#: every stored page (intake 78b03d11).
KNOWLEDGE_BASE_FAMILY = "knowledge-base"
#: Every other synced editorial row: articles, episodes, books, people, FAQs,
#: downloads, media, the course catalogue copies and a resource page's website
#: overrides (``content``).  On 9 Dec 2026 a content sync's row writes bumped
#: the global generation and orphaned every stored page, including lessons and
#: homework that never read the synced rows (intake 51f0348a).
CONTENT_FAMILY = "content"
FAMILIES: tuple[str, ...] = (
    EVENTS_FAMILY,
    COURSE_CATALOGUE_FAMILY,
    COURSES_FAMILY,
    KNOWLEDGE_BASE_FAMILY,
    CONTENT_FAMILY,
)
#: The public project gallery's per-repository enrichment and facet rows
#: (``courses.projectrepo*``).  An enrichment import saved them one row per
#: commit: on 10 Dec 2026, filed under ``courses``, ~4,300 bumps in two hours
#: dropped every course page, the courses sitemap on each crawler sweep and
#: every member's home entry (intakes 3d5da444, 5dc7f3e2).  Opt-in: outside
#: ``FAMILIES``, so only the pages and values that name it (the project
#: gallery, the course landing's showcase) carry its token; an unreviewed view
#: or an unscoped value never re-renders for an import.
PROJECT_GALLERY_FAMILY = "project-gallery"
OPT_IN_FAMILIES: tuple[str, ...] = (PROJECT_GALLERY_FAMILY,)
#: Every family with a token: the default set plus the opt-in ones.
ALL_FAMILIES: tuple[str, ...] = FAMILIES + OPT_IN_FAMILIES
#: Families whose token turns over at most once per this many seconds (a
#: minimum re-render age, as ``COUNT_FRESHNESS_SECONDS`` is for counts).  A
#: write inside the window is recorded as pending and the first lookup after
#: the window rotates the token, so a page is at most that much behind.
FAMILY_MIN_RERENDER_SECONDS: dict[str, int] = {PROJECT_GALLERY_FAMILY: 60}

#: Models (``label_lower``) of a family, checked before the app-level map.
_FAMILY_BY_MODEL: dict[str, str] = {
    "courses.course": COURSE_CATALOGUE_FAMILY,
    "courses.cohort": COURSE_CATALOGUE_FAMILY,
    "content.eventsource": EVENTS_FAMILY,
    "content.eventmergedidentity": EVENTS_FAMILY,
    "courses.projectrepoenrichment": PROJECT_GALLERY_FAMILY,
    "courses.projectrepofacet": PROJECT_GALLERY_FAMILY,
    # A resource page's website overrides: only the downloads pages read them,
    # but every other content-reading page may share the family (intake 51f0348a).
    "content.resourcepagesettings": CONTENT_FAMILY,
    # A cohort's event series binding: the cohort page's series link (intake 8885c3d4).
    "event_registrants.cohortsignupevents": COURSES_FAMILY,
}

#: Public models inside an app listed in ``_NON_PUBLIC_CACHE_APPS``.
_PUBLIC_MODELS_IN_PRIVATE_APPS = frozenset({"event_registrants.cohortsignupevents"})

#: App labels (``AppConfig.label``) whose remaining models form a family.
#: Pinned against the app registry by ``core.tests.test_anonymous_page_cache``.
_FAMILY_BY_APP: dict[str, str] = {
    "events": EVENTS_FAMILY,
    "courses": COURSES_FAMILY,
    "cb_curriculum": COURSES_FAMILY,
    "cb_coursework": COURSES_FAMILY,
    "cb_homework_steps": COURSES_FAMILY,
    "academy": COURSES_FAMILY,
    "cb_knowledge_base": KNOWLEDGE_BASE_FAMILY,
    # Synced editorial rows (articles, episodes, books, people, FAQs,
    # downloads, media, course copies) and the resource overrides; the event
    # identity rows above and the private social pictures below keep their own
    # mapping (intake 51f0348a).
    "content": CONTENT_FAMILY,
}

#: ``content.synceddocument`` rows by ``content_kind``: the kinds only the
#: wiki reads join the knowledge-base family.  Every other kind -- and a write
#: whose row is unknown (a queryset update) -- joins the content family, so a
#: content sync orphans only the pages that read the synced tables instead of
#: every stored page (intake 51f0348a).  Pinned against the podwiki parser's
#: kinds by ``core.tests.test_page_cache_families``.
SYNCED_DOCUMENT_MODEL = "content.synceddocument"
_FAMILY_BY_DOCUMENT_KIND: dict[str, str] = {
    "wiki_graph": KNOWLEDGE_BASE_FAMILY,
    "wiki_search": KNOWLEDGE_BASE_FAMILY,
    "wiki_assets": KNOWLEDGE_BASE_FAMILY,
    "wiki_course_archive": KNOWLEDGE_BASE_FAMILY,
}

#: Cacheable views that read fewer than all families.  The value lists the
#: families the view's bytes depend on in addition to the global generation.
#: A view absent here depends on every family, so an unreviewed view can only
#: over-invalidate.  ``core.tests.test_anonymous_page_cache`` renders each
#: listed view cold and fails if it reads a table of a family it does not list.
VIEW_FAMILIES: dict[str, tuple[str, ...]] = {
    "content.public_views.podcast_transcript": (CONTENT_FAMILY,),
    # Intake a76a3764: unlisted, these were orphaned by every course project
    # or curriculum write, so anonymous books/people/wiki pages rarely hit.
    # Person and wiki pages credit event speakers (catalogue.people,
    # wiki_person_links), whose records carry their course.  Intake 51f0348a:
    # books, people and transcripts are synced rows, so they join the content
    # family and survive docs syncs, event edits and imports alike.
    "content.public_views.book_detail": (CONTENT_FAMILY,),
    "content.public_views.wiki_hub": (KNOWLEDGE_BASE_FAMILY, CONTENT_FAMILY),
    "content.public_views.person_detail": (
        EVENTS_FAMILY,
        COURSE_CATALOGUE_FAMILY,
        CONTENT_FAMILY,
    ),
    "content.public_views.wiki_detail": (
        EVENTS_FAMILY,
        COURSE_CATALOGUE_FAMILY,
        KNOWLEDGE_BASE_FAMILY,
        CONTENT_FAMILY,
    ),
    "content.public_views.wiki_graph": (KNOWLEDGE_BASE_FAMILY, CONTENT_FAMILY),
    "content.public_views.wiki_search": (
        EVENTS_FAMILY,
        COURSE_CATALOGUE_FAMILY,
        KNOWLEDGE_BASE_FAMILY,
        CONTENT_FAMILY,
    ),
    # Intake 78b03d11: unlisted, lessons, episodes, docs, blog, Academy and
    # FAQ pages were orphaned by every event edit (and, once the knowledge
    # base had a family, by every docs sync).  The cold-render test lists the
    # families each one reads.  Intake 51f0348a: the ones that read synced
    # rows join the content family, so a content sync re-renders them but a
    # docs sync, an event edit or an import leaves them alone.
    "content.public_views.collection_hub": (CONTENT_FAMILY,),
    "content.public_views.article_detail": (CONTENT_FAMILY,),
    "content.public_views.podcast_hub": (
        EVENTS_FAMILY,
        KNOWLEDGE_BASE_FAMILY,
        CONTENT_FAMILY,
    ),
    "content.public_views.podcast_detail": (
        EVENTS_FAMILY,
        KNOWLEDGE_BASE_FAMILY,
        CONTENT_FAMILY,
    ),
    "content.review_views.docs_home": (
        COURSE_CATALOGUE_FAMILY,
        COURSES_FAMILY,
        KNOWLEDGE_BASE_FAMILY,
    ),
    "content.review_views.docs_page": (KNOWLEDGE_BASE_FAMILY, CONTENT_FAMILY),
    "content.review_views.faq_home": (CONTENT_FAMILY,),
    "content.review_views.course_faq": (COURSE_CATALOGUE_FAMILY, CONTENT_FAMILY),
    "content.review_views.course_faq_module": (COURSE_CATALOGUE_FAMILY, CONTENT_FAMILY),
    "academy.views.page": (EVENTS_FAMILY, COURSE_CATALOGUE_FAMILY, CONTENT_FAMILY),
    # The two-segment shape (``/courses/<family>/<segment>``) is owned by
    # ``course_view``, which renders a cohort page or dispatches to the shared
    # module page (``cache_view_override``).  The page cache keys and validates
    # the dispatched module page under ``shared_module_view`` (intake
    # 769f237b): like a lesson it reads only the catalogue and the shared
    # curriculum, so an event or knowledge-base write must not orphan it.
    "courses.views.shared_course.shared_module_view": (COURSE_CATALOGUE_FAMILY, COURSES_FAMILY),
    "courses.views.shared_course.shared_lesson_view": (COURSE_CATALOGUE_FAMILY, COURSES_FAMILY),
    # The project gallery and the course landing's showcase are the only
    # pages that read enrichment and facet rows (intake 5dc7f3e2); every
    # other page leaves the opt-in family out and survives an import.
    "courses.views.site_project_gallery.site_project_gallery_view": ALL_FAMILIES,
    "courses.views.course.course_family_view": ALL_FAMILIES,
    # A scored homework's statistics (intake 8885c3d4): its own rows are kept
    # fresh by the homework's version (PAGE_DEPENDENCIES_ATTR,
    # courses.versioned_cache); left in the courses family, every learner
    # submission anywhere dropped every stats page.
    "courses.views.homework_statistics.homework_statistics": (COURSE_CATALOGUE_FAMILY,),
    # Votes, submissions and reviews are private writes: the project's version
    # (courses.versioned_cache) refreshes the list; enrichment rows are the
    # opt-in gallery family.
    "courses.views.site_project_gallery.project_gallery_view": (
        COURSE_CATALOGUE_FAMILY,
        COURSES_FAMILY,
        PROJECT_GALLERY_FAMILY,
    ),
    "content.public_views.events": (EVENTS_FAMILY, COURSE_CATALOGUE_FAMILY, CONTENT_FAMILY),
    "content.public_views.events_past": (EVENTS_FAMILY, COURSE_CATALOGUE_FAMILY, CONTENT_FAMILY),
    "content.public_views.event_detail": (EVENTS_FAMILY, COURSE_CATALOGUE_FAMILY, CONTENT_FAMILY),
    "content.public_views.event_detail_without_slug": (
        EVENTS_FAMILY,
        COURSE_CATALOGUE_FAMILY,
        CONTENT_FAMILY,
    ),
    "content.public_views.event_series_detail": (
        EVENTS_FAMILY,
        COURSE_CATALOGUE_FAMILY,
        CONTENT_FAMILY,
    ),
    # The feed renders synced articles, so a content sync refreshes it -- but
    # a registration, course or event write leaves it alone (intake 51f0348a).
    FEED_VIEW_PATH: (CONTENT_FAMILY,),
    # The Academy sitemap lists synced Academy rows and their lastmods only.
    ACADEMY_SITEMAP_VIEW_PATH: (CONTENT_FAMILY,),
    # The resource catalogue reads only synced worksheets, visible families,
    # website overrides and the next-cohort campaign: an event edit or a docs
    # sync must not orphan it (prod 14 Dec 2026: unscoped, every such write
    # re-rendered /resources/<slug> and held its p95 at seconds).
    "accounts.views.downloads.downloads_index": (
        CONTENT_FAMILY,
        COURSE_CATALOGUE_FAMILY,
        COURSES_FAMILY,
    ),
    "accounts.views.downloads.download_detail": (
        CONTENT_FAMILY,
        COURSE_CATALOGUE_FAMILY,
        COURSES_FAMILY,
    ),
}

#: The families each section sitemap lists (intake 3d5da444): one view serves
#: every section, and unscoped, any course or event write re-rendered all ten,
#: so a crawler sweeping them every few minutes nearly always missed.  A
#: section absent here depends on every family.  Pinned by the same
#: cold-render test as ``VIEW_FAMILIES``.
SECTION_SITEMAP_FAMILIES: dict[str, tuple[str, ...]] = {
    # The static entries name the database-owned Slack and resource pages,
    # both synced rows (intake 51f0348a).
    "main": (CONTENT_FAMILY,),
    # Cohorts, curricula and the gallery's existence (passed submissions);
    # unscoped, each gallery enrichment row re-rendered it (10 Dec 2026).
    "courses": (COURSE_CATALOGUE_FAMILY, COURSES_FAMILY),
    "blog": (CONTENT_FAMILY,),
    "podcast": (CONTENT_FAMILY,),
    "books": (CONTENT_FAMILY,),
    # Docs and wiki pages are knowledge-base rows (91d877a6 gave them a family).
    "docs": (KNOWLEDGE_BASE_FAMILY,),
    # FAQ courses are synced rows, as their lastmods are (intake 51f0348a).
    "faq": (CONTENT_FAMILY,),
    "wiki": (KNOWLEDGE_BASE_FAMILY,),
    # The people list credits event speakers, as the person pages do, and the
    # rows it lists are synced (intake 51f0348a).
    "people": (EVENTS_FAMILY, COURSE_CATALOGUE_FAMILY, CONTENT_FAMILY),
    "events": (EVENTS_FAMILY, COURSE_CATALOGUE_FAMILY, CONTENT_FAMILY),
}


def view_families(view_path: str | None, kwargs: dict[str, Any] | None = None) -> tuple[str, ...]:
    """The families a cacheable view's page depends on (all when unreviewed).

    ``kwargs`` are the URL's arguments; a section sitemap's families depend on
    its section.
    """

    if view_path is None:
        return FAMILIES
    if view_path == SECTION_SITEMAP_VIEW_PATH:
        section = str((kwargs or {}).get("section") or "")
        return SECTION_SITEMAP_FAMILIES.get(section, FAMILIES)
    return VIEW_FAMILIES.get(view_path, FAMILIES)


def _family_key(family: str) -> str:
    # Sorts after every page key, like the global generation (see above).
    return f"{_GENERATION_KEY}:{family}"


def _seed_tokens(found: dict[str, Any], keys: list[str]) -> dict[str, str] | None:
    """Fill in tokens missing from ``found`` for ``keys``; ``None`` on failure.

    ``add`` only writes when the key is absent, so concurrent workers seed one
    token and a loser of that race simply re-renders once its differently
    stamped entry misses the shared token.  Only the loser reads the token
    back: the winner already knows what it stored, so a cold cache costs one
    write per missing token and no second read (intake 633ca85c).

    The missing tokens go out in one round trip (``add_many_nx``) instead of
    one ``add`` each: a cold anonymous cache paid six sequential Redis round
    trips here, about 90 ms on the production link.  Backends without the
    batch primitive keep the per-key loop.
    """

    backend = _backend()
    tokens: dict[str, str] = {}
    missing: list[str] = []
    seeds: dict[str, str] = {}
    for key in keys:
        existing = found.get(key)
        if existing:
            tokens[key] = existing
            continue
        seeds[key] = _new_token()
        missing.append(key)
    if not missing:
        return tokens
    add_many = getattr(backend, "add_many_nx", None)
    if callable(add_many):
        try:
            won = add_many({key: (seeds[key], _GENERATION_TTL_SECONDS) for key in missing})
        except Exception:
            won = {}
        losers = [key for key in missing if not won.get(key, False)]
        for key in missing:
            if won.get(key, False):
                tokens[key] = seeds[key]
        if losers:
            try:
                refetched = backend.get_many(losers)
            except Exception:  # A cache backend outage renders normally.
                return None
            for key in losers:
                stored = refetched.get(key)
                if not stored:
                    return None
                tokens[key] = stored
        return tokens
    for key in missing:
        try:
            if backend.add(key, seeds[key], _GENERATION_TTL_SECONDS):
                tokens[key] = seeds[key]
                continue
            stored = backend.get(key)
        except Exception:  # A cache backend outage renders normally.
            return None
        if not stored:
            return None
        tokens[key] = stored
    return tokens


def _generation_tokens(families: tuple[str, ...]) -> dict[str, str] | None:
    """The global token and one per family, keyed by cache key; ``None`` on outage."""

    keys = [_GENERATION_KEY, *(_family_key(family) for family in families)]
    try:
        return _seed_tokens(_backend().get_many(keys), keys)
    except Exception:  # A cache backend outage renders normally.
        return None


def cache_generation(
    families: tuple[str, ...] | None = None, *, tokens: dict[str, str] | None = None
) -> str | None:
    """A token that changes on every invalidating write of ``families``.

    Callers outside the page cache (``core.shared_public_cache``,
    ``core.public_page_refresh``, the member home) key public values on it.
    Without ``families`` it combines the global generation with every
    default family's (``FAMILIES``; an opt-in family such as the project
    gallery only when named); with them, the global generation and only those families, so a
    value that never reads, say, events survives an event write (intake
    78b03d11).  ``None`` means the backend is failing right now; callers treat
    that as "do not trust stored values".
    """

    if tokens is None:
        tokens = _request_tokens()
    if tokens is None:
        return None
    # Without ``families``: the default set; opt-in families only by name.
    wanted = {
        _GENERATION_KEY,
        *(_family_key(family) for family in (FAMILIES if families is None else families)),
    }
    tokens = {key: value for key, value in tokens.items() if key in wanted}
    return hashlib.sha256("|".join(tokens[key] for key in sorted(tokens)).encode()).hexdigest()[:32]


def family_generation(
    families: tuple[str, ...], *, tokens: dict[str, str] | None = None
) -> str | None:
    """A token that changes only when a write to one of ``families`` commits.

    For per-viewer values that read only those families (the signed-in member
    home reads course rows): unlike ``cache_generation`` it ignores the global
    generation, so an article sync or a settings edit keeps them.  Read with
    the request's other tokens (one round trip); ``None`` on a backend outage.
    """

    if tokens is None:
        tokens = _request_tokens()
    if tokens is None:
        return None
    try:
        parts = [tokens[_family_key(family)] for family in sorted(families)]
    except KeyError:
        return None
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:32]


def _all_generation_keys() -> list[str]:
    return [_GENERATION_KEY, *(_family_key(family) for family in ALL_FAMILIES)]


def _pending_key(family: str) -> str:
    """A throttled family's write that has not turned its token over yet."""

    return f"{_family_key(family)}:pending"


def _pending_keys() -> list[str]:
    return [_pending_key(family) for family in FAMILY_MIN_RERENDER_SECONDS]


def _clock() -> float:
    """Wall-clock seconds for token ages (one seam for tests)."""

    return time.time()


def _new_token(now: float | None = None) -> str:
    """A fresh generation token that records when it was made (``_token_born``)."""

    return f"{uuid.uuid4().hex}.{_clock() if now is None else now:.3f}"


def _token_born(token: Any) -> float | None:
    """When ``token`` was made; ``None`` for a token from before tokens were dated."""

    if not isinstance(token, str) or "." not in token:
        return None
    try:
        return float(token.split(".", 1)[1])
    except ValueError:
        return None


def _rotate_throttled(family: str, current: Any, reason: str, now: float) -> str | None:
    """Replace ``family``'s token ``current``; ``None`` when another process just did.

    One claim per token value: concurrent lookups that all find the same
    token due elect one of them, so the family turns over once.
    """

    backend = _backend()
    key = _family_key(family)
    if not backend.add(f"{key}:rotating:{current}", 1, FAMILY_MIN_RERENDER_SECONDS[family]):
        return None
    token = _new_token(now)
    backend.set(key, token, _GENERATION_TTL_SECONDS)
    _forget_generation()
    logger.info("anonymous_page_cache_invalidated model=%s family=%s", reason or "-", family)
    return token


def _settle_throttled(found: dict[str, Any]) -> None:
    """Turn over each throttled family whose pending write has waited out its window.

    ``found`` is a lookup's ``get_many`` result (tokens and pending marks);
    a rotated token replaces the one in ``found``.  Never raises.
    """

    now = _clock()
    for family, min_age in FAMILY_MIN_RERENDER_SECONDS.items():
        pending = found.get(_pending_key(family))
        current = found.get(_family_key(family))
        if not isinstance(pending, dict) or not current:
            continue
        born = _token_born(current)
        at = pending.get("at")
        if born is not None and (
            not isinstance(at, (int, float)) or at <= born or now - born < min_age
        ):
            continue
        try:
            rotated = _rotate_throttled(family, current, str(pending.get("reason") or ""), now)
        except Exception:  # A cache backend outage keeps the current token.
            continue
        if rotated is not None:
            found[_family_key(family)] = rotated


def _request_tokens() -> dict[str, str] | None:
    """Every generation token, read at most once per request.

    Every ``shared_public_value`` key embeds the generation, so without the
    memo each shared value cost its own Redis round trip.  A write committed
    by this request drops the memo (``invalidate_anonymous_page_cache``); a
    bump by another worker mid-request is seen by the next request, exactly
    as a page rendered a moment earlier would be.
    """

    from core.request_cache import memoized

    return memoized(_GENERATION_MEMO_KEY, _tokens_with_companions)


#: Request-memo key for the companion values read with the tokens.
COMPANION_MEMO_KEY = ("core.page_cache", "companions")


def _tokens_with_companions() -> dict[str, str] | None:
    """The generation tokens, plus this request's companion keys in the same round trip.

    ``core.shared_public_cache.token_companion_keys`` names the page's shared
    prefetch manifest (intake 949f18e6), so a signed-in page reads the
    generation and its manifest with one ``get_many``.
    """

    keys = _all_generation_keys()
    companions = _companion_keys()
    try:
        found = _backend().get_many([*keys, *_pending_keys(), *companions])
        _settle_throttled(found)
        _remember_companions(found, companions)
        return _seed_tokens(found, keys)
    except Exception:  # A cache backend outage renders normally.
        return None


def _companion_keys() -> list[str]:
    try:
        from core.shared_public_cache import token_companion_keys

        return token_companion_keys()
    except Exception:
        return []


def _remember_companions(found: dict[str, Any], companions: list[str]) -> None:
    from core.request_cache import current_memo

    memo = current_memo()
    if companions and memo is not None:
        memo[COMPANION_MEMO_KEY] = {key: found.get(key) for key in companions}


def _lookup_tokens(
    found: dict[str, Any], companions: tuple[str, ...] | list[str] = ()
) -> dict[str, str] | None:
    """Every token from a page-cache lookup's read, seeding absent ones; memoised.

    The lookup's ``get_many`` already read every generation key, so a miss
    renders, reads its shared values and stores its page on these tokens
    without reading them again -- on a cold cache too, where the absent
    tokens are seeded here once instead of by the lookup and again by the
    render (intake 633ca85c).
    """

    from core.request_cache import current_memo

    try:
        tokens = _seed_tokens(found, _all_generation_keys())
    except Exception:  # A cache backend outage renders normally.
        tokens = None
    memo = current_memo()
    if memo is not None:
        memo[_GENERATION_MEMO_KEY] = tokens
        _remember_companions(found, list(companions))
    return tokens


def _forget_generation() -> None:
    from core.request_cache import current_memo

    memo = current_memo()
    if memo is not None:
        memo.pop(_GENERATION_MEMO_KEY, None)


def reset_page_cache_state() -> None:
    """Drop stored pages and the generation (tests only)."""

    try:
        _backend().clear()
    except Exception:
        pass


def invalidate_anonymous_page_cache(*, reason: str = "", family: str | None = None) -> None:
    """Orphan stored anonymous pages so the next lookup re-renders.

    Stored pages are keyed by path, so orphaning means replacing a shared
    generation token their entries carry: every worker (and the worker
    container) reads the same token from the same backend, so the very next
    request anywhere re-renders.  Without ``family`` the global token changes
    and every page goes; with one, only pages that read that family
    (``VIEW_FAMILIES``).  The bump itself is one cache write, so a content
    sync that writes hundreds of rows churns the cache once per commit
    instead of serving any of the pre-sync bytes afterwards.
    """

    key = _GENERATION_KEY if family is None else _family_key(family)
    if family in FAMILY_MIN_RERENDER_SECONDS:
        _invalidate_throttled(family, reason)
        return
    try:
        _backend().set(key, _new_token(), _GENERATION_TTL_SECONDS)
        # The next read in this request sees the new token, not the memo.
        _forget_generation()
        # Drop this worker's process-local event/person bundles: they front
        # the shared values above, so without this the same worker would
        # serve the pre-write composition for up to 5 s after the commit.
        try:
            from content.person_content import clear_person_view_local
            from content.public_views import clear_event_bundle_local

            clear_event_bundle_local()
            clear_person_view_local()
        except Exception:
            pass
        if reason:
            logger.info(
                "anonymous_page_cache_invalidated model=%s family=%s",
                reason,
                family or "all",
            )
    except Exception:  # A cache backend outage must never fail the writer.
        logger.warning("anonymous page cache invalidation failed", exc_info=True)


def _invalidate_throttled(family: str, reason: str) -> None:
    """Turn ``family`` over now if its token is old enough, else mark the write pending.

    A pending write is applied by the first lookup after the token's
    ``FAMILY_MIN_RERENDER_SECONDS`` (``_settle_throttled``), so an import
    that writes every few seconds re-renders the family's pages at most once
    per window and logs one invalidation per window, not one per call.
    """

    now = _clock()
    key = _family_key(family)
    try:
        backend = _backend()
        current = backend.get(key)
        born = _token_born(current)
        if (
            current is None or born is None or now - born >= FAMILY_MIN_RERENDER_SECONDS[family]
        ) and _rotate_throttled(family, current, reason, now) is not None:
            return
        backend.set(_pending_key(family), {"at": now, "reason": reason}, _GENERATION_TTL_SECONDS)
        _forget_generation()
    except Exception:  # A cache backend outage must never fail the writer.
        logger.warning("anonymous page cache invalidation failed", exc_info=True)


#: App labels that hold only per-user, session, auth, or private operational
#: state and never change the bytes of an anonymous public page. Skipping them
#: stops login/signup/registration bursts (e.g. newsletter click spikes) from
#: churning the anonymous page cache on every write.
#:
#: Every entry must be a real installed app label (``AppConfig.label``, not the
#: Python package path): community-base apps register as ``cb_jobs``,
#: ``cb_mail`` and so on.  A misspelled label is silently ignored and lets the
#: churn back in, so ``core.tests.test_anonymous_page_cache`` pins every entry
#: against the app registry.
_NON_PUBLIC_CACHE_APPS = frozenset(
    {
        "sessions",
        "auth",
        "account",
        "socialaccount",
        "accounts",
        "accounts_ext",
        "admin",
        "event_registrants",
        "event_qna",
        "slack_access",
        "onboarding",
        "surveys",
        # Durable job intents: every queued, leased, retried and finished job
        # writes here (measured ~13 writes/min on prod on 7 Dec 2026, enough
        # on its own to orphan every stored page every few seconds).
        "cb_jobs",
        # Mail delivery bookkeeping (deliveries, unsubscribes, callbacks).
        "cb_mail",
        "cb_device_login",
        "cb_api",
    }
)

#: Specific per-user / operational models inside mixed apps whose writes never
#: alter anonymous public pages (``label_lower``; pinned against the registry
#: by the same test as the app list).
_NON_PUBLIC_CACHE_MODELS = frozenset(
    {
        "core.auditevent",
        "core.indexnowpingstate",
        # Django's model registry rows: post_migrate writes one per new model on
        # a boot after a release that adds one, which orphaned every stored
        # page on that deploy although no page renders them (intake 51f0348a).
        "contenttypes.contenttype",
        # The Relay catalog version each mail purpose pins; only durable mail
        # delivery reads it.  The boot's import_mail_templates writes it on
        # any deploy that ships a mail template change, which orphaned every
        # stored page on that deploy (intake a76a3764).
        "core.mailtemplatepublication",
        # A queued newsletter signup (deleted once Relay answers); no page reads it.
        "core.pendingnewslettersignup",
        # The stored answer of a failed Relay request; only the dead-work
        # notice reads it.
        "core.relayrequestfailure",
        "courses.enrollment",
        "courses.submission",
        "courses.projectsubmission",
        "courses.unitreadstate",
        "courses.sharedlessonreadstate",
        "courses.pendingcourseregistration",
        # A learner's request to claim registrations made under another
        # address: per-account, never on a public page.
        "courses.registrationclaim",
        # One row per normalized address that confirms registrations (added
        # in b0acd217).  Unlisted, it caused every anonymous_page_cache_
        # invalidated event on 9 Dec 2026 (about one every 3 minutes).
        "courses.emailverification",
        # Redacted evidence of one curriculum import attempt; no public view
        # reads it, and the imported rows invalidate on their own commit.
        "courses.coursecurriculumimportrun",
        "courses.courseoperatorscope",
        "courses.cmphistoryimportprogress",
        "courses.wrappedshare",
        "courses.wrappedsharecount",
        "courses.leaderboardcomplaint",
        "cb_curriculum.unitprogress",
        "events.eventaudienceinvitation",
        "events.eventintegrationattempt",
        # A lazily rendered social card: pages name its URL from their own
        # content, so storing the picture never changes a page's bytes.
        "content.socialimage",
        # Learner work and operational bookkeeping that no cacheable public view
        # reads (real traffic on 7 Dec 2026 wrote homework answers, reviews and
        # idempotency/rate records several times a minute, each one orphaning
        # every stored page).  Pinned against the registry by the same test.
        "courses.answer",
        "cb_coursework.answer",
        "courses.criteriaresponse",
        "cb_coursework.criteriaresponse",
        "courses.peerreview",
        "cb_coursework.peerreview",
        "cb_homework_steps.homeworkdraft",
        "courses.announcementdelivery",
        "core.idempotencyrecord",
        "core.operation",
        "core.staffsession",
        "events.eventreminder",
        "management_auth.apirateadmission",
        "management_auth.apiratesubject",
        "management_auth.managementidempotencyrecord",
        # Package-owned learner/enrollment/profile/operational mirrors and
        # per-user records missed by the initial list (real traffic on 7 Dec
        # 2026 still churned the entire page cache every 30-90 s on homework
        # saves, enrollments, welcome/profile edits, and sync logs).
        "academy.academysignup",
        # The daily page-view counter: every Academy view writes one row.
        "academy.academypageview",
        "cb_config.settingchange",
        "cb_content_sync.contentsource",
        "cb_content_sync.synclog",
        "cb_content_sync.webhooklog",
        "cb_coursework.certificatereissueitem",
        "cb_coursework.homeworkstatistics",
        "cb_coursework.leaderboardcomplaint",
        "cb_coursework.peerreviewbatch",
        "cb_coursework.profilenamecorrectionaudit",
        "cb_coursework.projectevaluationscore",
        "cb_coursework.projectstatistics",
        "cb_coursework.projectsubmission",
        "cb_coursework.projectvote",
        "cb_coursework.submission",
        "cb_coursework.userwrappedstatistics",
        "cb_curriculum.certificate",
        "cb_curriculum.courseenrollment",
        "cb_curriculum.enrollment",
        "cb_studio.membernote",
        "content.podcastepisodepicture",
        "courses.cmphistoryclaim",
        "courses.cmphistoryimportbinding",
        # A course's ownership record only controls which sets Studio can
        # assign. The selected project and its criteria set invalidate public
        # pages when they change.
        "courses.coursereviewcriteriaset",
        "courses.homeworkstatistics",
        "courses.invitecode",
        "courses.learnerprofile",
        "courses.projectevaluationscore",
        "courses.projectstatistics",
        "courses.projectvote",
        "courses.registrationdigest",
        "courses.userwrappedstatistics",
        "events.eventfeedback",
        "events.seriesoccurrenceoptout",
        "management_auth.apicredential",
        "management_auth.apiprincipal",
        # Partner links route a visitor through their session; staff manage
        # the codes in Studio and no public page renders one.
        "partners.partnercode",
        "partners.partnerredemption",
        # Per-enrollment certificate closeout ledger; only deadline closeout
        # and notice jobs read it, never a public page.
        "courses.automatedcertificateissue",
        # Printed on the rendered certificate files only.
        "courses.certificatesigner",
        # Per-occurrence Studio/Dapier livestream state machine; publishing a
        # stream link writes events.event via launch_event, which invalidates
        # the events family on its own commit.
        "event_livestream.eventlivestream",
        # Isolated rehearsal rows (no Event, no mail, no public listing).
        "event_livestream.livestreamrehearsal",
    }
)

#: Models whose writes change what an anonymous public page shows: content,
#: courses, curricula, events, settings and navigation.  A write to one of
#: them orphans every stored page.  This list is not consulted at runtime (an
#: unclassified model already invalidates, the safe default); it exists so
#: ``core.tests.test_anonymous_page_cache`` can require every installed model
#: to be classified as public-affecting, private or count-only, and a new
#: per-user or per-address model cannot silently churn the whole cache again.
_PUBLIC_CACHE_MODELS = frozenset(
    {
        "cb_config.setting",
        "cb_coursework.homework",
        "cb_coursework.project",
        "cb_coursework.projectcriteriaassignment",
        "cb_coursework.projectcriteriasetassignment",
        "cb_coursework.projectresultsnotification",
        "cb_coursework.projectresultsnotificationrecipient",
        "cb_coursework.question",
        "cb_coursework.registrationcampaign",
        "cb_coursework.reviewcriteria",
        "cb_coursework.reviewcriteriaset",
        "cb_coursework.testimonial",
        "cb_coursework.wrappedstatistics",
        "cb_curriculum.cohort",
        "cb_curriculum.cohortmodule",
        "cb_curriculum.course",
        "cb_curriculum.courseinstructor",
        "cb_curriculum.curriculumimportrun",
        "cb_curriculum.module",
        "cb_curriculum.unit",
        "cb_knowledge_base.knowledgebasepage",
        "cb_knowledge_base.person",
        "content.activecontentpath",
        "content.contentasset",
        "content.contentdocument",
        "content.contentrelation",
        "content.contentrelease",
        "content.contentsource",
        "content.eventmergedidentity",
        "content.eventsource",
        # A resource page's website overrides (title, lead, target URL).
        "content.resourcepagesettings",
        "content.synceddocument",
        "core.newsletteroffer",
        "core.operationalsetting",
        "core.sitenavigationentry",
        "core.sitenavigationmenu",
        "core.sponsor",
        "core.sponsorplacementassignment",
        "courses.announcement",
        "courses.announcementassignment",
        "courses.announcementtemplate",
        "courses.announcementtemplateversion",
        "courses.certificatetemplate",
        "courses.cohort",
        "courses.cohortannouncementplan",
        "courses.cohortbuilditem",
        "courses.cohortsharedmodule",
        "courses.course",
        # A family's directory sponsors, drawn on its landing page.
        "courses.coursesponsor",
        "courses.curriculumflowitem",
        "courses.curriculumroutealias",
        "courses.homework",
        "courses.homeworksolution",
        "courses.module",
        "courses.project",
        "courses.projectcriteriaassignment",
        "courses.projectrepoenrichment",
        # A repository's facet chips and live-demo link on the public gallery.
        "courses.projectrepofacet",
        "courses.question",
        "courses.referralreward",
        "courses.referralrewardset",
        "courses.registrationcampaign",
        "courses.reviewcriteria",
        "courses.sharedcurriculum",
        "courses.sharedcurriculumasset",
        "courses.sharedlesson",
        "courses.sharedmodule",
        "courses.testimonial",
        "courses.unit",
        "courses.wrappedstatistics",
        "events.event",
        "events.eventhost",
        "events.eventpublicidsequence",
        "events.eventseries",
        "events.host",
        "sites.site",
    }
)

#: Models whose writes only move a public *count* (registered learners on the
#: course list and course pages, registered attendees on the home page and the
#: events timeline).  They must still reach anonymous readers, but bumping the
#: generation on each of them turns a registration spike -- exactly when the
#: site is busiest -- into a cold render of every page.  Instead such a write
#: records when counts last changed, and a stored page older than that is
#: re-rendered once it is at least ``COUNT_FRESHNESS_SECONDS`` old.  The edge
#: already serves these pages for up to 60 seconds, so a count can lag by at
#: most that same order of time; content, course, event and settings writes
#: still invalidate immediately.
_COUNT_ONLY_CACHE_MODELS = frozenset(
    {
        "courses.courseregistration",
        "cb_coursework.courseregistration",
        "events.eventregistration",
        "events.seriesregistration",
    }
)

#: Minimum age before a page that predates a count-only write is re-rendered.
#: Matches the edge's stale-while-revalidate window (300 s) so busy-hour
#: registration bursts refresh counts every ~5 minutes instead of every 30 s.
COUNT_FRESHNESS_SECONDS = 300

#: Cacheable views whose bytes never contain a live registration count, so a
#: count write cannot make them stale.  Anything not listed here (home,
#: upcoming events, event detail, course list, course family pages, person
#: pages that embed the event timeline) keeps the count-freshness rule; an
#: unreviewed view is count-sensitive by default.
COUNT_FREE_VIEWS = frozenset(
    {
        # Machine documents and resource pages list content, never a count
        # (intake 3d5da444): unlisted, every registration re-rendered them.
        FEED_VIEW_PATH,
        SECTION_SITEMAP_VIEW_PATH,
        ACADEMY_SITEMAP_VIEW_PATH,
        "accounts.views.downloads.downloads_index",
        "accounts.views.downloads.download_detail",
        "content.public_views.article_detail",
        "content.public_views.book_detail",
        "content.public_views.collection_hub",
        "content.public_views.events_past",
        "content.public_views.podcast_detail",
        "content.public_views.podcast_hub",
        "content.public_views.podcast_transcript",
        "content.public_views.wiki_detail",
        "content.public_views.wiki_graph",
        "content.public_views.wiki_hub",
        "content.public_views.wiki_search",
        "content.public_views.wiki_special",
        "content.review_views.docs_home",
        "content.review_views.docs_page",
        "content.review_views.faq_home",
        "content.review_views.course_faq",
        "content.review_views.course_faq_module",
        "content.review_views.slack",
        "core.views.sponsors",
        "core.views.tour",
        "courses.views.shared_course.shared_lesson_view",
        "courses.views.shared_course.shared_module_view",
        "courses.views.module_homework.module_homework_view",
        "courses.views.homework_statistics.homework_statistics",
        "courses.views.project_statistics.project_statistics",
        SITE_PROJECT_GALLERY_VIEW,
        "courses.views.site_project_gallery.project_gallery_view",
        "courses.views.wrapped.wrapped_view",
        "courses.views.registration.registration_providers_fragment_view",
        "courses.views.course_leaderboard.leaderboard_view",
    }
)

_COUNTS_CHANGED_KEY = f"{_CACHE_KEY_PREFIX}:zzz-counts-changed-at"

#: How long after a stored page is orphaned (a generation, family, count-mark
#: or dependency moved) an anonymous request is still served the stored bytes
#: instead of rendering synchronously (stale-while-refresh at origin, intake
#: 60469e10).  The first stale hit queues one re-render on the worker
#: container (``core.public_page_refresh`` drains the queue every ~15 s, so an
#: edit is normally visible within a minute); the bound caps how long an edit
#: takes to reach every reader even if the worker never runs.  Ten minutes:
#: a count-mark stale is served at most ~5 minutes past the 300 s freshness
#: floor, and a missed worker still converges on a synchronous render soon.
STALE_WHILE_REFRESH_SECONDS = 600

#: Views that never serve a stale page: their bytes decide the visitor's next
#: action (registration state) or branch on a moment in time (a homework's
#: deadline notice), so a stored copy past its invalidation re-renders
#: synchronously instead of serving ``X-Page-Cache: STALE``.  Every other
#: cacheable view serves a stored copy younger than
#: ``STALE_WHILE_REFRESH_SECONDS`` while the worker re-renders it.  Pinned by
#: ``core.tests.test_page_cache_stale_refresh``.
STALE_SYNC_ONLY_VIEWS = frozenset(
    {
        # The registration card renders availability and state server-side;
        # a stale "registration open" past the close (or the reverse)
        # misdirects the signup action itself, not just a count.
        "content.public_views.event_detail",
        "content.public_views.event_detail_without_slug",
        # The series signup form and its outcome, same reason as above.
        "content.public_views.event_series_detail",
        # The deadline notice branches server-side (``{% if deadline_passed %}``)
        # and changes the submit call-to-action at the deadline; the entry's
        # TTL is already capped at the deadline and a stale copy must not
        # cross it.
        "courses.views.homework.homework_view",
    }
)

#: Cap on queued stale pages: the worker drains the queue every ~15 s, so a
#: longer backlog means it is down and pages converge via synchronous renders
#: at the staleness bound instead.  The queue is best-effort; serving stale is
#: governed by the bound, never by whether the queue accepted the page.
STALE_PENDING_MAX_ENTRIES = 200

#: Views whose pages are made only of synced content and code-owned markup:
#: the count-free views and person pages.  They are kept for a day
#: (``view_ttl``); pages with live registration state (home, upcoming events,
#: course pages) for an hour.  Every page is keyed by the render fingerprint
#: (``_key_scope``).
RELEASE_STABLE_VIEWS = COUNT_FREE_VIEWS | {"content.public_views.person_detail"}

#: A view sets this attribute on its response when this particular page may
#: stay at the edge for the long quiet window although its view does not (a
#: past event; ``website.cutover._QUIET_EDGE_VIEWS``).  A stored entry keeps
#: the mark so a page-cache hit is retained the same way.
QUIET_RESPONSE_ATTR = "dtc_quiet_edge_page"

#: A count-sensitive view sets this attribute on its response when this page
#: shows no live registration count: a person with no upcoming event lists
#: only past events, whose counts no longer move (as on ``events_past``).  The
#: stored entry keeps the mark and a count write then never re-renders it, so
#: a registration does not orphan every person page (intake a76a3764).  A new
#: upcoming event for the person is an event write and bumps its family.
COUNT_FREE_RESPONSE_ATTR = "dtc_count_free_page"

#: Request attribute a view sets to ``{default-cache key: value}``: the version
#: keys its page was rendered under.  The stored entry keeps them and a hit is
#: served only while every key still holds the same value, for pages whose
#: data never bumps the generation (one extra cache read, no database).
PAGE_DEPENDENCIES_ATTR = "page_cache_dependencies"

#: Request attribute a view sets to an ``int`` number of seconds when its
#: page turns stale at a known moment (a homework's deadline notice): the
#: stored entry lives no longer than that.  Zero or less stores nothing.
PAGE_TTL_CAP_ATTR = "page_cache_ttl_cap"

#: Absolute UTC epoch time of the next state transition in the rendered body.
#: Retained on hits so an edge refill cannot extend the page past that instant.
PAGE_TRANSITION_AT_ATTR = "page_cache_transition_at"

#: Per-view TTL overrides, seconds.
VIEW_TTL_SECONDS: dict[str, int] = {}


def view_ttl(view_path: str | None) -> int:
    """How long a stored page of ``view_path`` is kept."""

    path = view_path or ""
    if path in VIEW_TTL_SECONDS:
        return VIEW_TTL_SECONDS[path]
    if path in RELEASE_STABLE_VIEWS:
        return RELEASE_STABLE_PAGE_TTL_SECONDS
    return PAGE_CACHE_TTL_SECONDS


#: Framework bookkeeping models outside the app registry (so not on the
#: lists above, which a test pins against the registry).  Django's migration
#: recorder writes one row per migration a boot applies; a data migration's
#: own rows still invalidate through their models.  Unlisted, every deploy
#: that shipped a migration orphaned every stored page (intake a76a3764).
_BOOKKEEPING_MODELS = frozenset({"migrations.migration"})


def _write_kind(sender: Any) -> str:
    """``"private"``, ``"count"`` or ``"content"`` for a model write."""

    meta = getattr(sender, "_meta", None)
    if meta is None:
        return "content"
    if meta.label_lower in _PUBLIC_MODELS_IN_PRIVATE_APPS:
        return "content"
    if (
        meta.app_label in _NON_PUBLIC_CACHE_APPS
        or meta.label_lower in _NON_PUBLIC_CACHE_MODELS
        or meta.label_lower in _BOOKKEEPING_MODELS
    ):
        return "private"
    if meta.label_lower in _COUNT_ONLY_CACHE_MODELS:
        return "count"
    return "content"


def mark_public_counts_changed() -> None:
    """Record that a public count moved; see ``_COUNT_ONLY_CACHE_MODELS``."""

    try:
        _backend().set(_COUNTS_CHANGED_KEY, time.time(), _GENERATION_TTL_SECONDS)
    except Exception:  # A cache backend outage must never fail the writer.
        logger.warning("anonymous page cache count mark failed", exc_info=True)


#: Set while a caller saves count-only rows whose count mark it hands to a
#: durable job (see ``count_mark_deferred``).
_COUNT_MARK_DEFERRED: ContextVar[bool] = ContextVar("page_cache_count_mark_deferred", default=False)


@contextmanager
def count_mark_deferred() -> Iterator[None]:
    """Skip the public-count mark for count-only writes inside the block.

    The mark is a write to the cache table (three primary statements after
    commit).  A request that writes a registration and queues a job in the
    same transaction leaves the mark to that job (``note_model_write``), as
    the confirm click does (intake 8fe34533); counts may lag
    ``COUNT_FRESHNESS_SECONDS`` by design.  Content writes still invalidate.
    The caller owns the mark: every job it queues must make it.
    """

    token = _COUNT_MARK_DEFERRED.set(True)
    try:
        yield
    finally:
        _COUNT_MARK_DEFERRED.reset(token)


#: Set inside ``coalesced_invalidations``: ``{family: model label}`` of the
#: content writes the block made, bumped once each when the block ends.
_COALESCED: ContextVar[dict[str | None, str] | None] = ContextVar(
    "page_cache_coalesced_invalidations", default=None
)


@contextmanager
def coalesced_invalidations() -> Iterator[None]:
    """Bump each written family once when the block ends, not once per commit.

    A content sync commits each page in its own transaction (the shared
    package's upsert), so the per-commit dedupe in ``_handle_model_write``
    still bumped once per changed row: 112 knowledge-base bumps for one docs
    push on 9 Dec 2026 (intake 78b03d11).  Inside this block a content write
    only records its family; on exit (also on an error, since earlier rows
    may have committed) every recorded family is bumped once, after the
    enclosing transaction commits if there is one.  A page rendered while the
    block runs is orphaned by that final bump, so nothing stale outlives the
    sync.  Count-only and private writes behave as outside the block.
    """

    if _COALESCED.get() is not None:
        yield
        return
    written: dict[str | None, str] = {}
    token = _COALESCED.set(written)
    try:
        yield
    finally:
        _COALESCED.reset(token)
        if written:
            from django.db import transaction

            def bump() -> None:
                for family, label in written.items():
                    invalidate_anonymous_page_cache(reason=label, family=family)

            transaction.on_commit(bump)


def _handle_model_write(sender: Any = None, **kwargs: Any) -> None:
    """Bump the generation on any content-affecting database write while enabled.

    Reads never reach this receiver, and serving a public page performs no
    writes. Per-user session, auth, signup, and learner-activity models are
    excluded so login/registration spikes (such as newsletter sends) do not
    churn the anonymous page cache; all content, course, event, and settings
    writes still invalidate immediately on commit.
    """

    instance = kwargs.get("instance")
    if not _enabled():
        return
    kind = _write_kind(sender)
    if kind == "private":
        return
    if kind == "count" and _COUNT_MARK_DEFERRED.get():
        return
    from django.db import transaction

    meta = getattr(sender, "_meta", None)
    model_label = getattr(meta, "label_lower", "") if meta is not None else ""
    connection = transaction.get_connection()
    if kind == "count":
        connection.on_commit(mark_public_counts_changed)
        return
    # One bump per family per commit, not one per row: every callback
    # registered until a commit runs them shares one batch, and only the first
    # to run for a family bumps it.  On 9 Dec 2026 each course-repo curriculum
    # import saved ~500 lessons and assets in one transaction and bumped the
    # generation ~500 times.
    family = _write_family(sender, instance)
    coalesced = _COALESCED.get()
    if coalesced is not None:
        coalesced.setdefault(family, model_label)
        return
    batch = getattr(connection, "_page_cache_invalidation_batch", None)
    if batch is None or batch["closed"]:
        batch = {"closed": False, "done": set()}
        connection._page_cache_invalidation_batch = batch

    def callback() -> None:
        batch["closed"] = True
        if family in batch["done"]:
            return
        batch["done"].add(family)
        invalidate_anonymous_page_cache(reason=model_label, family=family)

    connection.on_commit(callback)


def _write_family(sender: Any, instance: Any = None) -> str | None:
    """The family a content write belongs to, or ``None`` for the global generation."""

    meta = getattr(sender, "_meta", None)
    if meta is None:
        return None
    if meta.label_lower == SYNCED_DOCUMENT_MODEL:
        return _FAMILY_BY_DOCUMENT_KIND.get(
            str(getattr(instance, "content_kind", "") or ""), CONTENT_FAMILY
        )
    return _FAMILY_BY_MODEL.get(meta.label_lower) or _FAMILY_BY_APP.get(meta.app_label)


def note_model_write(model: Any) -> None:
    """Handle a write to ``model`` that sent no ``post_save`` (a queryset update).

    Same effect as the receiver: on commit, a count-only model marks counts
    changed and a content model invalidates; private models do nothing.
    """

    _handle_model_write(sender=model)


#: Set when the path resolved to no URL pattern (an unmatched 404).
UNRESOLVED_ENVIRON_KEY = "dtc.unresolved"


def _resolved_view_path(request: HttpRequest) -> str | None:
    """Resolve the view that will serve this request, without raising.

    New-style middleware runs before Django sets ``request.resolver_match``
    (resolution happens just ahead of the view), so the cache resolves the
    path itself instead of relying on handler ordering.  Anything
    unresolvable bypasses the cache.
    """

    from django.urls import Resolver404, resolve

    try:
        match = resolve(request.path_info)
    except Resolver404:
        # The access log's route label reads this instead of resolving again.
        request.META[UNRESOLVED_ENVIRON_KEY] = "1"
        return None
    if getattr(request, "resolver_match", None) is None:
        request.resolver_match = match
    func = match.func
    view_class = getattr(func, "view_class", None)
    if view_class is not None:
        return f"{view_class.__module__}.{view_class.__name__}"
    module = getattr(func, "__module__", None)
    name = getattr(func, "__name__", None)
    if not module or not name:
        return None
    return f"{module}.{name}"


def _anonymous_unmatched_404(request: HttpRequest) -> HttpResponse | None:
    """The 404 for an anonymous GET whose path matched no URL pattern, or ``None``.

    The cache has just failed to resolve the path.  Passing the request on
    would run the rest of the middleware stack only for Django to resolve the
    same path again (a full scan of every pattern) and call the 404 handler.
    For a cookie-free, query-free, credential-free request on a public prefix
    nothing below this middleware can change that outcome, so the handler runs
    here: crawlers walking missing URLs cost one resolve (intake 9da950e8).
    """

    from core.views import _anonymous_404_cacheable, page_not_found

    if not _anonymous_404_cacheable(request):
        return None
    return page_not_found(request)


def _query_is_cacheable(view_path: str, raw_query_string: str) -> bool:
    """Only the reviewed query grammar may address a stored page.

    Mirrors ``core.middleware.response_may_stay_shareable``: a shareable view
    absent from the query map admits no query at all, so only its canonical
    path is cacheable; a listed view admits exactly its reviewed selectors.
    """

    if not raw_query_string:
        return True
    allowlist = QUERY_ALLOWLISTS.get(view_path)
    if allowlist is None:
        return False
    return request_query_keys(raw_query_string) <= allowlist


#: Query keys only the browser reads: the view renders the same bytes with or
#: without them, so a request carrying nothing else is served (and stores) the
#: canonical page.  The podcast ``?t=<seconds>`` cue is read by the player
#: script from the address; keying each second separately made every chapter
#: link a cold render (intake 2a3f03c4: crawlers walking every chapter link
#: of an episode left 95% of episode requests missing the cache).
CLIENT_ONLY_QUERY_KEYS: dict[str, frozenset[str]] = {
    "content.public_views.podcast_detail": frozenset({"t"}),
    "content.public_views.podcast_transcript": frozenset({"t"}),
}


#: Views whose response reads no query parameter but the ones listed here and
#: the view's reviewed selectors (``QUERY_ALLOWLISTS``), audited per view
#: (intake 9da950e8).  For these, every other parameter -- ``utm_*``,
#: ``gclid``, ``fbclid``, an unknown ``?foo=`` -- is dropped from the request
#: before the view runs and from the page key, so a tagged link is served the
#: canonical page from the cache instead of a cold render, and creates no
#: session.  A request carrying a listed key still bypasses: the view reads it
#: (it changes the bytes, or has a side effect such as remembering a cohort or
#: an invite in the session).  A view absent here keeps the fail-closed rule:
#: any key outside its allowlist bypasses.  Views left out on purpose: the
#: wiki hub and docs home (``?q=`` and ``if request.GET``), wiki search, the
#: project galleries (any query makes the page ``noindex``), Wrapped, the
#: registration providers fragment and redirect-only routes.
QUERY_READ_KEYS: dict[str, frozenset[str]] = {
    HOME_VIEW_PATH: frozenset(),
    "core.views.sponsors": frozenset(),
    "core.views.tour": frozenset(),
    "content.public_views.collection_hub": frozenset(),
    "content.public_views.events": frozenset(),
    "content.public_views.events_past": frozenset(),
    "content.public_views.event_series_detail": frozenset(),
    # ``?registered=`` renders the registration card's outcome message;
    # ``?confirmed=email`` adds that the onboarding link confirmed the address.
    "content.public_views.event_detail": frozenset({"registered", "confirmed"}),
    "content.public_views.podcast_hub": frozenset(),
    "content.public_views.article_detail": frozenset(),
    "content.public_views.book_detail": frozenset(),
    "content.public_views.person_detail": frozenset(),
    "content.public_views.podcast_detail": frozenset(),
    "content.public_views.podcast_transcript": frozenset(),
    "content.public_views.wiki_detail": frozenset(),
    "content.review_views.docs_page": frozenset(),
    "content.review_views.faq_home": frozenset(),
    "content.review_views.course_faq_module": frozenset(),
    # ``?join=1`` renders the private Join Slack panel (intake 2955fb98): the
    # view reads it, so it must bypass the shared page and never be dropped.
    "content.review_views.slack": frozenset({"join"}),
    "courses.views.course_list.course_list": frozenset(),
    # ``?ref=`` (``courses.services.invite_links.INVITE_QUERY_PARAM``; listed
    # as ``invite`` until fa3ac061, so an anonymous invite visit was served
    # the stored page and never recorded) records the visit in the session.
    # ``?cohort=`` is read nowhere since fed3a200 (a cohort lives only in the
    # URL path, ``courses.services.course_context``), so a lesson or module
    # URL carrying it is the bare page (intake fa3ac061: 85 full renders a
    # night).  Module URLs resolve to ``course_view``.
    "courses.views.course.course_family_view": frozenset({"ref"}),
    "courses.views.course.course_view": frozenset({"ref"}),
    "courses.views.shared_course.shared_lesson_view": frozenset(),
    "courses.views.shared_course.shared_module_view": frozenset(),
    "courses.views.course_leaderboard.leaderboard_view": frozenset({"page"}),
}

#: Views on a private route name (``core.middleware.PRIVATE_ROUTE_NAMES``:
#: never shared at the edge, ``private, no-store`` on the way out) whose
#: *anonymous* rendering is still the same bytes for every anonymous visitor.
#: The origin page cache may share it among anonymous visitors only; the outer
#: response policy keeps the edge directive private.  Empty since the score
#: breakdown left the page cache (intake 2a615bbd).
ORIGIN_SHARED_PRIVATE_VIEWS: frozenset[str] = frozenset()


def _origin_shares_private_route(request: HttpRequest, view_path: str) -> bool:
    from core.middleware import PRIVATE_PREFIXES

    return (
        view_path in ORIGIN_SHARED_PRIVATE_VIEWS
        and not getattr(request, "private_response_required", False)
        and not any(request.path.startswith(prefix) for prefix in PRIVATE_PREFIXES)
    )


#: A longer raw query is never canonicalised; it bypasses as before.
MAX_IGNORED_QUERY_LENGTH = 1024

#: Request attribute holding the query the view must see when ignorable
#: parameters were dropped (the middleware swaps it in around the view).
_CANONICAL_QUERY_ATTR = "_page_cache_canonical_query"


def _query_name(segment: str) -> str:
    return unquote_plus(segment.split("=", 1)[0])


def addressed_query(view_path: str, raw_query: str) -> str | None:
    """The part of ``raw_query`` that addresses the stored page; ``None`` bypasses.

    For a view in ``QUERY_READ_KEYS`` the parameters it never reads are
    dropped and the reviewed selectors kept verbatim; for any other view the
    whole query must pass its allowlist, as before.
    """

    if not raw_query:
        return ""
    reads = QUERY_READ_KEYS.get(view_path)
    if reads is None or len(raw_query) > MAX_IGNORED_QUERY_LENGTH:
        return raw_query if _query_is_cacheable(view_path, raw_query) else None
    segments = [segment for segment in raw_query.split("&") if segment]
    names = {_query_name(segment) for segment in segments}
    if names & reads:
        return None
    selectors = QUERY_ALLOWLISTS.get(view_path, frozenset())
    return "&".join(segment for segment in segments if _query_name(segment) in selectors)


#: The two-segment course route's dispatched view (intake 769f237b).
#:
#: ``/courses/<family>/<segment>`` resolves to ``course_view`` whether the
#: segment names a cohort or a shared module; the view dispatches the latter
#: to ``shared_module_view`` and records it in ``request.cache_view_override``.
#: The override exists only after the view runs, so a pre-view lookup cannot
#: see it.  The lookup therefore considers both pages for that shape; the
#: store keys the dispatched page under its override.
COURSE_TWO_SEGMENT_VIEW = "courses.views.course.course_view"
DISPATCHED_MODULE_VIEW = "courses.views.shared_course.shared_module_view"


def _lookup_view_candidates(resolved_view: str | None, kwargs: Any) -> list[str]:
    """The views whose stored page this request may be served from, in order.

    The ambiguous two-segment course shape may render a cohort page (stored
    under ``course_view``) or a shared module page (stored under its
    override).  Paths are distinct per page (a module slug never equals a
    cohort identifier of the same family), so at most one candidate key
    exists; trying both costs one shared ``get_many``.
    """

    if resolved_view == COURSE_TWO_SEGMENT_VIEW and isinstance(kwargs, dict):
        if "cohort_identifier" in kwargs:
            return [DISPATCHED_MODULE_VIEW, COURSE_TWO_SEGMENT_VIEW]
    return [resolved_view] if resolved_view is not None else []


def _canonical_raw_query(view_path: str, original_query: str) -> str | None:
    """The addressed query folded the way ``lookup_key`` folds it."""

    raw_query = addressed_query(view_path, original_query)
    if raw_query is None:
        return None
    if raw_query and view_path in CLIENT_ONLY_QUERY_KEYS:
        if request_query_keys(raw_query) <= CLIENT_ONLY_QUERY_KEYS[view_path]:
            raw_query = ""
    return raw_query


def store_view_path(request: HttpRequest, resolved_view: str | None) -> str | None:
    """The view a rendered response must be keyed and validated under.

    Honours the dispatcher's ``cache_view_override`` (``core.middleware.
    request_view_path``); before the view runs there is no override, so this
    is for the post-view store path only.
    """

    override = getattr(request, "cache_view_override", None)
    if isinstance(override, str) and override in CACHEABLE_VIEWS:
        return override
    return resolved_view


def lookup_key(request: HttpRequest) -> str | None:
    """The cache key for this request, or ``None`` when it must bypass.

    Every ``None`` direction is fail-closed: unresolvable views, unlisted
    views, credentialed or private requests, and non-canonical queries all
    render normally.

    Honours the dispatcher's ``cache_view_override`` when it is already set
    (a post-view call such as the boot warm's outcome check), so the key
    names the page that was rendered, not the dispatcher.
    """

    if not _enabled() or request.method != "GET":
        return None
    view_path = store_view_path(request, _resolved_view_path(request))
    if view_path is None or view_path not in CACHEABLE_VIEWS:
        return None
    # Credential and privacy policy lives in core.middleware; this module
    # shares it rather than restating who counts as anonymous, so a new
    # credential cookie shape stays private here automatically.
    from core.middleware import _is_credential_bearing_request, _is_private_surface

    if _is_private_surface(request) and not _origin_shares_private_route(request, view_path):
        return None
    if _is_credential_bearing_request(request) and not session_shares_public_page(
        request, view_path
    ):
        return None
    original_query = request.META.get("QUERY_STRING", "")
    raw_query = addressed_query(view_path, original_query)
    if raw_query is None:
        return None
    if raw_query != original_query:
        setattr(request, _CANONICAL_QUERY_ATTR, raw_query)
    if raw_query and view_path in CLIENT_ONLY_QUERY_KEYS:
        if request_query_keys(raw_query) <= CLIENT_ONLY_QUERY_KEYS[view_path]:
            # The server renders these keys' pages byte-identically with or
            # without them, so every value shares the canonical entry.
            raw_query = ""
    return _page_key(view_path, request.path_info, raw_query)


def _page_key(view_path: str, path_info: str, raw_query: str) -> str:
    query_hash = hashlib.sha256(raw_query.encode("utf-8")).hexdigest()
    # The key carries no generation: invalidation is decided by comparing the
    # entry's stored generation against the shared token, so a bump orphans
    # every stored page without touching each key (see invalidate_anonymous_
    # page_cache).
    return (
        f"{_CACHE_KEY_PREFIX}:v{PAGE_CACHE_KEY_VERSION}:{_key_scope(view_path)}"
        f":{view_path}:{path_info}:{query_hash}"
    )


def drop_stored_pages(view_path: str, paths: list[str]) -> None:
    """Delete the stored canonical (query-free) pages of ``view_path`` at ``paths``.

    For a page whose data lives in models that do not bump the generation
    (the leaderboard's scores): its owner drops exactly its own pages when
    that data changes, without orphaning every other page.

    The ambiguous two-segment shape stores the dispatched module page under
    its override, so dropping either side drops both keys.
    """

    if not _enabled() or not paths:
        return
    views = {view_path}
    if view_path in (COURSE_TWO_SEGMENT_VIEW, DISPATCHED_MODULE_VIEW):
        views = {COURSE_TWO_SEGMENT_VIEW, DISPATCHED_MODULE_VIEW}
    try:
        _backend().delete_many([_page_key(view, path, "") for view in views for path in paths])
    except Exception:  # A cache backend outage must never fail the writer.
        logger.warning("anonymous page drop failed view=%s", view_path, exc_info=True)


#: Key scope prefix of pages keyed by the render fingerprint; a release scope
#: (the fallback when no fingerprint can be computed) never starts so.
RENDER_SCOPE_PREFIX = "render-"


def _key_scope(view_path: str) -> str:
    """The render fingerprint every stored page is keyed by (intake 949f18e6).

    Keyed by the release, each of ~6 releases an hour emptied the page cache
    and the boot warm re-rendered ~2,400 pages every time.  What makes an
    anonymous page's bytes is the templates, template tags, settings and hashed
    static names (``core.render_fingerprint``) -- so a release that changes
    none of them keeps serving, and one that changes any (a new static
    manifest included, so an older page never names a missing asset) misses.
    A Python-only change to markup bumps ``PAGE_CACHE_KEY_VERSION``; content
    writes still orphan pages through the generation, and the edge follows the
    same rule (``deploy.edge_refresh`` purges only on render-input changes).
    ``view_path`` is kept for callers; every view shares one scope.
    """

    del view_path
    from core.render_fingerprint import render_fingerprint

    fingerprint = render_fingerprint()
    if fingerprint:
        return f"{RENDER_SCOPE_PREFIX}{fingerprint}"
    return _release_identity()


def current_key_scope() -> str:
    """The scope segment this process's page keys carry (the warm skips its own)."""

    return _key_scope("")


def stored_release(key: str) -> str | None:
    """The release that rendered the entry under ``key`` (``None`` when absent)."""

    try:
        entry = _backend().get(key)
    except Exception:
        return None
    if not isinstance(entry, dict):
        return None
    return str(entry.get("release") or "")


#: Views whose page was reviewed for the session keys it reads (intake
#: 81894e85).  Each names a predicate ``(request, session) -> bool`` that is
#: true only when nothing in the visitor's session can change this view's
#: bytes; such a visitor is served (and may store) the anonymous page.  A view
#: absent here shares the anonymous page only with an empty session.
SESSION_NEUTRAL_VIEWS: dict[str, str] = {
    "content.public_views.event_detail": "content.public_views.event_detail_session_is_neutral",
}


def session_shares_public_page(request: HttpRequest, view_path: str) -> bool:
    """Whether a visitor whose only credential is a session gets the anonymous page.

    Most session cookies on public pages belong to nobody signed in: course
    pages remember the visitor's cohort, an abandoned sign-in leaves its OAuth
    state, an email registration remembers its event.  Treating every one of
    them as a credential sent those visitors past the page cache to a full
    render (intake 81894e85: 352 ms median on the event page).  This admits
    them only when every other signal is anonymous -- no signed-in user, no
    credential header, no cookie but the session and documented anonymous
    ones -- and the session is empty or the view's reviewed predicate says it
    holds nothing the page reads.  Anything unexpected fails closed.
    """

    from core.middleware import _CREDENTIAL_HEADER_NAMES, _is_anonymous_cookie

    session_cookie_name = getattr(settings, "SESSION_COOKIE_NAME", "sessionid")
    if session_cookie_name not in request.COOKIES:
        return False
    if any(
        not _is_anonymous_cookie(name) for name in request.COOKIES if name != session_cookie_name
    ):
        return False
    if any(request.headers.get(name) for name in _CREDENTIAL_HEADER_NAMES):
        return False
    user = getattr(request, "user", None)
    if user is None or user.is_authenticated:
        return False
    session = getattr(request, "session", None)
    if session is None:
        return False
    try:
        if not list(session.keys()):
            return True
        predicate_path = SESSION_NEUTRAL_VIEWS.get(view_path)
        if predicate_path is None:
            return False
        from django.utils.module_loading import import_string

        return bool(import_string(predicate_path)(request, session))
    except Exception:  # An unreadable session is never shared.
        logger.warning("session neutrality check failed", exc_info=True)
        return False


def _release_identity() -> str:
    """The running release, so a deploy never serves the previous code's pages.

    Stored pages go stale through database writes (the generation bump) or
    through code and template changes.  A deploy writes nothing, so without
    this segment a new release kept serving pages rendered by the old one
    until their TTL ran out.  Keying on the release also keeps an old task
    still draining during a rolling deploy from feeding the new one.
    """

    release = getattr(settings, "SOURCE_SHA", None) or getattr(settings, "VERSION", None)
    return str(release or "local")


def _storable_response(response: HttpResponse) -> bool:
    if response.status_code != 200:
        return False
    if getattr(response, "streaming", False):
        return False
    content_type = response.get("Content-Type", "")
    if not content_type.startswith(STORABLE_CONTENT_TYPES):
        return False
    if response.cookies or response.has_header("Set-Cookie"):
        return False
    directives = cache_control_directives(response.get("Cache-Control", ""))
    if directives.intersection({"private", "no-store", "no-cache"}):
        return False
    if not cache_vary_fields(response.get("Vary", "")) <= PUBLIC_CACHE_VARY_FIELDS:
        return False
    try:
        body = response.content
    except (AttributeError, ValueError):
        return False
    if not isinstance(body, (bytes, bytearray)) or len(body) > PAGE_CACHE_MAX_BODY_BYTES:
        return False
    return True


def _restore_stolen(backend: Any, stolen: dict[str, tuple[bytes, int]]) -> None:
    """Write stolen flush items back without the single-round-trip writer (tests)."""

    import pickle as _pickle

    by_ttl: dict[int, dict[str, Any]] = {}
    for stolen_key, (blob, seconds) in stolen.items():
        try:
            by_ttl.setdefault(int(seconds), {})[stolen_key] = _pickle.loads(blob)
        except Exception:
            continue
    for seconds, values in by_ttl.items():
        try:
            if len(values) == 1:
                sole_key, sole_value = next(iter(values.items()))
                backend.set(sole_key, sole_value, seconds)
            else:
                backend.set_many(values, seconds)
        except Exception:  # A cache backend outage must never fail a page.
            logger.warning("anonymous page cache store failed", exc_info=True)
            return


def store_response(
    key: str,
    response: HttpResponse,
    *,
    families: tuple[str, ...] = FAMILIES,
    dependencies: dict[str, Any] | None = None,
    ttl: int | None = None,
    recent_path: tuple[str, str, float, int] | None = None,
) -> None:
    """Store a freshly rendered anonymous page under its lookup key.

    ``families`` are the content families the page reads (``view_families``);
    the entry carries their tokens and the global one, and stops matching once
    any of them is bumped.  ``dependencies`` (``PAGE_DEPENDENCIES_ATTR``) are
    default-cache version keys re-checked on every hit; ``ttl`` overrides the
    default lifetime.  ``recent_path`` (``_recent_path_visit``) is marked in
    the same Redis command as the page, so a recorded miss costs one write.
    """

    if not _enabled() or not _storable_response(response):
        return
    tokens = _request_tokens()
    if tokens is None:
        # A backend that cannot even hold the generation token cannot be
        # relied on to serve a consistent page either; skip storing so the
        # next request tries again from scratch.
        return
    stored_at = _clock()
    entry = {
        "generation": tokens[_GENERATION_KEY],
        "families": {family: tokens[_family_key(family)] for family in families},
        "stored_at": stored_at,
        "status": response.status_code,
        # Compressed: the anonymous_pages Redis is capped at 512 MB with
        # allkeys-lru, and ~100 KB raw pages let only ~5,000 fit, fewer than
        # two releases' worth of the sitemap, so the boot warm-up's pages were
        # evicted within minutes (intake a76a3764).  HTML shrinks ~5x.
        "body_z": zlib.compress(bytes(response.content), _BODY_COMPRESSION_LEVEL),
        "content_type": response.get("Content-Type", "text/html; charset=utf-8"),
        "cache_control": response.get("Cache-Control", ""),
        "vary": response.get("Vary", ""),
        "quiet": bool(getattr(response, QUIET_RESPONSE_ATTR, False)),
        "count_free": bool(getattr(response, COUNT_FREE_RESPONSE_ATTR, False)),
        "release": _release_identity(),
        "keep_noindex": bool(getattr(response, KEEP_NOINDEX_ATTR, False)),
    }
    if dependencies:
        entry["dependencies"] = dict(dependencies)
    if (transition_at := getattr(response, PAGE_TRANSITION_AT_ATTR, None)) is not None:
        entry["transition_at"] = transition_at
    if ttl is None:
        ttl = PAGE_CACHE_TTL_SECONDS
    try:
        backend = _backend()
        stolen: dict[str, tuple[bytes, int]] = {}
        try:
            from core.shared_public_cache import take_flush_items

            stolen = take_flush_items()
        except Exception:
            stolen = {}
        pickled_write = getattr(backend, "set_many_pickled", None)
        if (stolen or recent_path) and callable(pickled_write):
            # One round trip for the page and every shared value this request
            # built (plus the grown manifest), instead of one write for the
            # page now and one for the values when the request ends.
            import pickle as _pickle

            try:
                items = dict(stolen)
                items[key] = (_pickle.dumps(entry, _pickle.HIGHEST_PROTOCOL), ttl)
                if recent_path is None:
                    pickled_write(items)
                else:
                    pickled_write(items, recent_path=recent_path)
            except Exception:  # A cache backend outage must never fail a page.
                logger.warning("anonymous page cache store failed", exc_info=True)
                return
        else:
            if stolen:
                # No single-round-trip writer (tests, local database cache):
                # put the values back for the request-end write.
                try:
                    from core import shared_public_cache as _spc
                    from core.request_cache import current_memo as _memo

                    memo = _memo()
                    state = memo.get(_spc._PREFETCH_MEMO_KEY) if memo is not None else None
                    if isinstance(state, _spc._Prefetch):
                        for stolen_key, stolen_value in stolen.items():
                            state.pending.setdefault(stolen_key, stolen_value)
                    else:
                        _restore_stolen(backend, stolen)
                except Exception:
                    _restore_stolen(backend, stolen)
            backend.set(key, entry, ttl)
            if recent_path is not None:
                # No single-round-trip writer: mark the visit on its own.
                backend.record_recent_path(*recent_path)
    except Exception:  # A cache backend outage must never fail a page.
        logger.warning("anonymous page cache store failed", exc_info=True)
        return
    _mark_last_modified(response, stored_at)


#: Set while the worker re-renders a queued stale page: the worker's own
#: request must render synchronously (and store the fresh entry) instead of
#: being served the stale copy its tick is draining.
_FORCE_SYNC_REFRESH: ContextVar[bool] = ContextVar("page_cache_force_sync_refresh", default=False)
_RENEW_BEFORE: ContextVar[float | None] = ContextVar("page_cache_renew_before", default=None)


@contextmanager
def force_sync_render(*, renew_before: float | None = None) -> Iterator[None]:
    """Render synchronously inside the block, never serving a stale copy.

    The worker's stale-queue drain (``core.public_page_refresh``) wraps its
    re-render request in this: a token mismatch renders and stores fresh
    bytes instead of returning ``X-Page-Cache: STALE``, so the drain converges
    instead of re-queueing its own work. A refresher can also renew a fresh
    entry older than ``renew_before`` without deleting it before rendering.
    Visitor requests never set it.
    """

    token = _FORCE_SYNC_REFRESH.set(True)
    renewal = _RENEW_BEFORE.set(renew_before)
    try:
        yield
    finally:
        _RENEW_BEFORE.reset(renewal)
        _FORCE_SYNC_REFRESH.reset(token)


def _due_for_renewal(entry: dict[str, Any]) -> bool:
    cutoff = _RENEW_BEFORE.get()
    if cutoff is None:
        return False
    stored_at = entry.get("stored_at")
    return not isinstance(stored_at, (int, float)) or stored_at <= cutoff


def _stale_pending_key(page_key: str) -> str:
    """The queued re-render of one stale page, keyed by lookup key."""

    digest = hashlib.sha256(page_key.encode("utf-8")).hexdigest()
    return f"{_CACHE_KEY_PREFIX}:zzz-stale-pending:{digest}"


#: The queued stale pages the worker has yet to re-render: a list of
#: ``{"key": lookup key, "path": full path, "at": queued-at}``.  The worker
#: (``core.public_page_refresh``) drains it every tick; entries also expire on
#: their own pending key, so an undrained page converges via a synchronous
#: render at the staleness bound instead of queueing forever.
_STALE_PENDING_INDEX_KEY = f"{_CACHE_KEY_PREFIX}:zzz-stale-pending-index"


def queue_stale_refresh(page_key: str, full_path: str) -> bool:
    """Queue one worker re-render of the stale page under ``page_key``.

    Single-flight across web replicas (intake 60469e10): the pending entry
    itself is the ``cache.add`` claim, so the first stale hit records the page
    and later stale hits keep serving the stored bytes.  The worker deletes
    the pending entry when it refreshes, so a page orphaned again afterwards
    re-queues; while a refresh is still pending there is nothing to add.
    ``True`` when this call queued it.  Never raises.
    """

    try:
        backend = _backend()
        now = _clock()
        if not backend.add(
            _stale_pending_key(page_key),
            {"path": full_path, "at": now},
            STALE_WHILE_REFRESH_SECONDS,
        ):
            return False
        try:
            index = backend.get(_STALE_PENDING_INDEX_KEY) or []
            entries = [
                entry for entry in index if isinstance(entry, dict) and entry.get("key") != page_key
            ]
            entries.append({"key": page_key, "path": full_path, "at": now})
            backend.set(
                _STALE_PENDING_INDEX_KEY,
                entries[-STALE_PENDING_MAX_ENTRIES:],
                STALE_WHILE_REFRESH_SECONDS,
            )
        except Exception:
            logger.warning("anonymous page stale index update failed", exc_info=True)
        return True
    except Exception:  # A cache backend outage must never fail a page.
        logger.warning("anonymous page stale queue failed", exc_info=True)
        return False


def read_stale_pending() -> list[dict[str, Any]]:
    """The queued stale pages (``[]`` on a backend outage); the worker drains these."""

    try:
        index = _backend().get(_STALE_PENDING_INDEX_KEY)
    except Exception:
        logger.warning("anonymous page stale index read failed", exc_info=True)
        return []
    if not isinstance(index, list):
        return []
    return [entry for entry in index if isinstance(entry, dict) and entry.get("key")]


def drop_stale_pending(page_key: str) -> None:
    """Forget the queued re-render of ``page_key`` (the worker refreshed it)."""

    try:
        backend = _backend()
        backend.delete(_stale_pending_key(page_key))
        index = backend.get(_STALE_PENDING_INDEX_KEY)
        if isinstance(index, list):
            backend.set(
                _STALE_PENDING_INDEX_KEY,
                [entry for entry in index if entry.get("key") != page_key],
                STALE_WHILE_REFRESH_SECONDS,
            )
    except Exception:  # Best-effort: the pending entry expires on its own.
        logger.warning("anonymous page stale drop failed", exc_info=True)


def replace_stale_pending(entries: list[dict[str, Any]]) -> None:
    """Replace the pending queue index (the worker's drain prunes finished entries)."""

    try:
        _backend().set(
            _STALE_PENDING_INDEX_KEY,
            entries[-STALE_PENDING_MAX_ENTRIES:],
            STALE_WHILE_REFRESH_SECONDS,
        )
    except Exception:  # Best-effort: the next drain re-reads and rewrites.
        logger.warning("anonymous page stale index replace failed", exc_info=True)


def _stale_serveable(entry: dict[str, Any]) -> bool:
    """Whether a mismatched entry may still be served stale (younger than the bound)."""

    stored_at = entry.get("stored_at")
    if not isinstance(stored_at, (int, float)):
        return False
    age = _clock() - stored_at
    return 0 <= age < STALE_WHILE_REFRESH_SECONDS


#: Independent of page TTL, render scope and content generation.
RECENT_PATHS_KEY = f"{_CACHE_KEY_PREFIX}:zzz-recent-paths"
RECENT_PATHS_SECONDS = 24 * 3600


def _recent_path_visit(request: HttpRequest) -> tuple[str, str, float, int] | None:
    """Describe a cacheable public path visit from the production WSGI server."""
    # The release warmer always starts with the homepage.
    if request.path_info == "/":
        return None
    if not request.META.get("SERVER_SOFTWARE", "").startswith("gunicorn/"):
        return None
    if request.META.get("HTTP_USER_AGENT", "").startswith("dtc-edge-warm/"):
        return None
    from core.cache_backends import FailOpenRedisCache
    from core.middleware import _is_credential_bearing_request

    if _is_credential_bearing_request(request) or not isinstance(_backend(), FailOpenRedisCache):
        return None
    return RECENT_PATHS_KEY, request.path_info, time.time(), RECENT_PATHS_SECONDS


def _record_recent_path(request: HttpRequest) -> None:
    if (visit := _recent_path_visit(request)) is not None:
        _backend().record_recent_path(*visit)


#: Response attribute holding when the page's bytes were rendered into the
#: page cache (epoch seconds).  ``website.cutover`` sends it as
#: ``Last-Modified`` and answers ``If-Modified-Since`` from it (intake a76a3764).
STORED_AT_ATTR = "dtc_page_stored_at"


def _mark_last_modified(response: HttpResponse, stored_at: float) -> None:
    setattr(response, STORED_AT_ATTR, stored_at)


#: zlib level for stored page bodies: level 6 takes ~1 ms for a 100 KB page.
_BODY_COMPRESSION_LEVEL = 6


def _entry_body(entry: dict[str, Any]) -> Any:
    """The page bytes of a stored entry; entries stored before compression keep ``body``."""

    if "body_z" in entry:
        return zlib.decompress(entry["body_z"])
    return entry["body"]


def cached_response(
    key: str,
    *,
    count_sensitive: bool = True,
    families: tuple[str, ...] = FAMILIES,
    view_path: str | None = None,
) -> HttpResponse | None:
    """Rebuild a stored anonymous page, or ``None`` on a miss or outage.

    ``count_sensitive`` is false for a view that renders no registration count
    (see ``COUNT_FREE_VIEWS``): a count write then never re-renders it.
    ``families`` must be the ones the entry was stored with (``view_families``).

    Stale-while-refresh (intake 60469e10): when the entry's generation, family,
    count mark or dependency moved but the entry is younger than
    ``STALE_WHILE_REFRESH_SECONDS`` — and ``view_path`` is not in
    ``STALE_SYNC_ONLY_VIEWS`` — the stored bytes are served with
    ``X-Page-Cache: STALE`` instead of a synchronous render.  The caller queues
    the worker re-render (``queue_stale_refresh``); the next request after it
    is a fresh hit.
    """

    generation_keys = _all_generation_keys()
    companions = _companion_keys()
    try:
        # One round trip for the entry, every generation, the count mark and
        # the page's shared prefetch manifest (intake fa3ac061).
        found = _backend().get_many(
            [key, _COUNTS_CHANGED_KEY, *generation_keys, *_pending_keys(), *companions]
        )
    except Exception:  # A cache backend outage renders normally.
        logger.warning("anonymous page cache lookup failed", exc_info=True)
        return None
    _settle_throttled(found)
    # A miss renders next; its shared values and its store reuse this read.
    tokens = _lookup_tokens(found, companions)
    entry = found.get(key)
    if not isinstance(entry, dict):
        return None
    if tokens is None:
        # Unknown freshness (a backend outage mid-lookup) renders normally,
        # as before: only a known mismatch may serve stale.
        return None
    freshness = _entry_freshness(
        entry,
        tokens=tokens,
        families=families,
        count_sensitive=count_sensitive,
        counts_changed_at=found.get(_COUNTS_CHANGED_KEY),
    )
    if freshness == "fresh":
        return None if _due_for_renewal(entry) else _response_from_entry(entry, "HIT")
    if freshness == "unknown" or _FORCE_SYNC_REFRESH.get():
        # The worker's own re-render is never served the stale copy it is
        # draining, so the drain converges instead of re-queueing its work.
        return None
    if view_path in STALE_SYNC_ONLY_VIEWS or not _stale_serveable(entry):
        return None
    return _response_from_entry(entry, "STALE")


def _response_from_entry(entry: dict[str, Any], cache_header: str) -> HttpResponse | None:
    """Rebuild a stored anonymous page labelled ``cache_header`` (``HIT`` or ``STALE``)."""

    transition_at = entry.get("transition_at")
    if transition_at is not None and transition_at <= _clock():
        return None
    try:
        body = _entry_body(entry)
        status = entry["status"]
        content_type = entry["content_type"]
    except (KeyError, zlib.error):
        return None
    if not isinstance(body, (bytes, bytearray)) or status != 200:
        return None
    response = HttpResponse(content=bytes(body), status=status, content_type=content_type)
    if transition_at is not None:
        setattr(response, PAGE_TRANSITION_AT_ATTR, transition_at)
    cache_control = entry.get("cache_control", "")
    if cache_control:
        response["Cache-Control"] = cache_control
    vary = entry.get("vary", "")
    if vary:
        response["Vary"] = vary
    if entry.get("quiet"):
        setattr(response, QUIET_RESPONSE_ATTR, True)
    if entry.get("keep_noindex"):
        setattr(response, KEEP_NOINDEX_ATTR, True)
    if isinstance(entry.get("stored_at"), (int, float)):
        _mark_last_modified(response, float(entry["stored_at"]))
    response["X-Page-Cache"] = cache_header
    return response


def _entry_freshness(
    entry: dict[str, Any],
    *,
    tokens: dict[str, str],
    families: tuple[str, ...],
    count_sensitive: bool,
    counts_changed_at: Any,
) -> str:
    """``"fresh"``, ``"stale"`` (a known mismatch) or ``"unknown"`` for a stored entry.

    ``"unknown"`` means freshness cannot be verified (a backend outage
    mid-lookup): the caller renders normally rather than serving stale it
    cannot verify.  Shared by ``cached_response`` and
    ``cached_response_for_candidates`` so a single entry and a candidate list
    judge mismatches identically.
    """

    # An entry written before the latest bump of the global generation or of
    # a family it reads (a committed write) is stale by construction.
    if entry.get("generation") != tokens[_GENERATION_KEY]:
        return "stale"
    stored_families = entry.get("families")
    if not isinstance(stored_families, dict):
        return "stale"
    for family in families:
        if stored_families.get(family) != tokens[_family_key(family)]:
            return "stale"
    dependencies = _dependencies_state(entry.get("dependencies"))
    if dependencies is None:
        return "unknown"
    if (
        count_sensitive
        and not entry.get("count_free")
        and _counts_are_stale(entry, counts_changed_at)
    ):
        return "stale"
    if not dependencies:
        return "stale"
    return "fresh"


def cached_response_for_candidates(
    candidates: list[tuple[str, tuple[str, ...], bool, str]],
    extra_values: dict[str, Any] | None = None,
) -> tuple[HttpResponse, str, str] | None:
    """Serve the first matching stored page among ``candidates`` in one round trip.

    Each candidate is ``(key, families, count_sensitive, view_path)``
    validated exactly as ``cached_response`` validates a single entry
    (stale-while-refresh included: ``view_path`` decides
    ``STALE_SYNC_ONLY_VIEWS``).  Paths are distinct per page, so at most one
    candidate key exists outside the post-fix transition, where a module path
    may still hold its pre-fix ``course_view`` entry until the TTL lapses.

    Returns ``(response, key, view_path)`` of the served entry: the key feeds
    the worker's re-render queue (``queue_stale_refresh``).  The first
    *fresh* candidate wins; when none is fresh but one is stale-serveable,
    that one is served with ``X-Page-Cache: STALE``.
    """

    if not candidates:
        return None
    keys = [key for key, _, _, _ in candidates]
    generation_keys = _all_generation_keys()
    companions = _companion_keys()
    extra_keys = tuple(extra_values) if extra_values is not None else ()
    try:
        found = _backend().get_many(
            [
                *keys,
                _COUNTS_CHANGED_KEY,
                *generation_keys,
                *_pending_keys(),
                *companions,
                *extra_keys,
            ]
        )
    except Exception:  # A cache backend outage renders normally.
        if extra_values is not None:
            extra_values.clear()
        logger.warning("anonymous page cache lookup failed", exc_info=True)
        return None
    _settle_throttled(found)
    tokens = _lookup_tokens(found, companions)
    if tokens is None:
        return None
    if extra_values is not None:
        for extra_key in extra_keys:
            if extra_key in found:
                extra_values[extra_key] = found[extra_key]
    counts_changed_at = found.get(_COUNTS_CHANGED_KEY)
    stale: tuple[HttpResponse, str, str] | None = None
    for key, families, count_sensitive, view_path in candidates:
        entry = found.get(key)
        if not isinstance(entry, dict):
            continue
        freshness = _entry_freshness(
            entry,
            tokens=tokens,
            families=families,
            count_sensitive=count_sensitive,
            counts_changed_at=counts_changed_at,
        )
        if freshness == "fresh":
            if _due_for_renewal(entry):
                continue
            response = _response_from_entry(entry, "HIT")
            if response is not None:
                return response, key, view_path
            continue
        if (
            freshness == "stale"
            and stale is None
            and not _FORCE_SYNC_REFRESH.get()
            and view_path not in STALE_SYNC_ONLY_VIEWS
            and _stale_serveable(entry)
        ):
            response = _response_from_entry(entry, "STALE")
            if response is not None:
                stale = (response, key, view_path)
    return stale


def lookup_candidates(
    request: HttpRequest,
) -> list[tuple[str, tuple[str, ...], bool, str]] | None:
    """The stored pages this request may be served from, or ``None`` to bypass.

    Each item is ``(key, families, count_sensitive, view_path)``.  The
    ambiguous two-segment course shape contributes both the dispatched module
    view and the cohort view; every other shape contributes its resolved view.
    """

    if not _enabled() or request.method != "GET":
        return None
    resolved_view = _resolved_view_path(request)
    if resolved_view is None:
        return None
    from core.middleware import _is_credential_bearing_request, _is_private_surface

    # On a homework GET the cache checks credentials before the durable
    # account middleware runs. Resolve Django's lazy user with its live join
    # here so a signed-in request does not pay two separate reads first.
    if (
        resolved_view == "courses.views.module_homework.module_homework_view"
        and getattr(settings, "SESSION_COOKIE_NAME", "sessionid") in request.COOKIES
        and hasattr(request, "user")
        and hasattr(request, "session")
    ):
        from accounts.middleware import _session_user_authenticated

        _session_user_authenticated(request)

    match = getattr(request, "resolver_match", None)
    kwargs = getattr(match, "kwargs", None)
    original_query = request.META.get("QUERY_STRING", "")
    candidates: list[tuple[str, tuple[str, ...], bool, str]] = []
    canonical_to_set: str | None = None
    for view_path in _lookup_view_candidates(resolved_view, kwargs):
        if view_path not in CACHEABLE_VIEWS:
            continue
        if _is_private_surface(request) and not _origin_shares_private_route(request, view_path):
            continue
        if _is_credential_bearing_request(request) and not session_shares_public_page(
            request, view_path
        ):
            continue
        raw_query = _canonical_raw_query(view_path, original_query)
        if raw_query is None:
            continue
        if raw_query != original_query and canonical_to_set is None:
            canonical_to_set = raw_query
        key = _page_key(view_path, request.path_info, raw_query)
        families = view_families(view_path, kwargs)
        candidates.append((key, families, view_path not in COUNT_FREE_VIEWS, view_path))
    if not candidates:
        return None
    if canonical_to_set is not None:
        setattr(request, _CANONICAL_QUERY_ATTR, canonical_to_set)
    return candidates


def _dependencies_state(dependencies: Any) -> bool | None:
    """Whether every version key the page was rendered under is unchanged.

    ``None`` means unknown (a backend outage): the caller renders normally
    rather than serving stale it cannot verify.
    """

    if not dependencies:
        return True
    if not isinstance(dependencies, dict):
        return False
    try:
        current = caches["default"].get_many(list(dependencies))
    except Exception:  # Unknown freshness renders normally.
        logger.warning("anonymous page dependency check failed", exc_info=True)
        return None
    return all(current.get(name) == value for name, value in dependencies.items())


def _dependencies_hold(dependencies: Any) -> bool:
    """Whether every version key the page was rendered under is unchanged."""

    return _dependencies_state(dependencies) is True


def _counts_are_stale(entry: dict[str, Any], counts_changed_at: Any) -> bool:
    """Whether a count moved after this page was stored and the page is old enough."""

    if not isinstance(counts_changed_at, (int, float)):
        return False
    stored_at = entry.get("stored_at")
    if not isinstance(stored_at, (int, float)):
        return True
    return stored_at < counts_changed_at and _clock() - stored_at >= COUNT_FRESHNESS_SECONDS


class AnonymousPageCacheMiddleware:
    """Serve and store anonymous public pages around the view.

    The middleware sits inside ``AuthenticationMiddleware`` (so
    ``request.user`` is resolved) and inside ``ResponsePolicyMiddleware`` (so
    the outer privacy policy still classifies served hits against the live
    request).  Lookup happens before the view: a hit returns without touching
    the database or the template, and a stale entry younger than
    ``STALE_WHILE_REFRESH_SECONDS`` is served with ``X-Page-Cache: STALE``
    while one re-render is queued for the worker.  Store happens after the view: only a
    ``200`` ``text/html`` response to the same anonymous request that passed
    lookup is kept, so credentialed responses can never enter the cache.
    """

    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response
        self._last_lookup_tokens: dict[str, str] | None = None

    def __call__(self, request: HttpRequest) -> HttpResponse:
        from core.access_log_context import PAGE_CACHE_ENVIRON_KEY
        from core.request_cache import current_memo

        candidates = lookup_candidates(request)
        if candidates is None:
            request.META[PAGE_CACHE_ENVIRON_KEY] = "bypass"
            if request.META.get(UNRESOLVED_ENVIRON_KEY):
                unmatched = _anonymous_unmatched_404(request)
                if unmatched is not None:
                    return unmatched
            return self._render_with_transition(request)
        if any(view == SITE_PROJECT_GALLERY_VIEW for _, _, _, view in candidates):
            from courses.views.site_project_gallery import gallery_lookup_extras

            extras = gallery_lookup_extras(
                request, self._last_lookup_tokens, getattr(request, _CANONICAL_QUERY_ATTR, None)
            )
            served = cached_response_for_candidates(candidates, extras)
        else:
            served = cached_response_for_candidates(candidates)
        # A worker may serve many other pages between gallery requests. Each
        # lookup checks all generations, so the gallery can start with the
        # latest hint. Its view still verifies the keys against its own read.
        memo = current_memo()
        if memo is not None:
            self._last_lookup_tokens = memo.get(_GENERATION_MEMO_KEY)
        if served is not None:
            hit, key, view_path = served
            if hit.headers.get("X-Page-Cache") == "STALE":
                # Served past its invalidation while the worker re-renders it
                # (intake 60469e10): one queued re-render per page, shared by
                # every stale hit until the worker refreshes or the bound ends.
                request.META[PAGE_CACHE_ENVIRON_KEY] = "stale"
                original_query = request.META.get("QUERY_STRING", "")
                canonical = _canonical_raw_query(view_path, original_query) or ""
                queue_stale_refresh(
                    key,
                    request.path_info + (f"?{canonical}" if canonical else ""),
                )
            else:
                request.META[PAGE_CACHE_ENVIRON_KEY] = "hit"
            _record_recent_path(request)
            return hit
        request.META[PAGE_CACHE_ENVIRON_KEY] = "miss"
        response = self._render_canonical(request)
        # The request was anonymous at lookup (or carried a session holding
        # nothing the page reads) and Django does not authenticate mid-view
        # for these routes; the outer policy middleware still forces private
        # on anything credentialed on the way out.  A view that wrote the
        # session it arrived with rendered for that visitor's state, so it is
        # never stored.
        carried_session = getattr(settings, "SESSION_COOKIE_NAME", "sessionid") in request.COOKIES
        session_written = carried_session and getattr(
            getattr(request, "session", None), "modified", True
        )
        # The store key follows the page that was rendered, not the
        # dispatcher: a two-segment module page is dispatched to
        # ``shared_module_view`` mid-view (``cache_view_override``).  Keying
        # and validating it as ``course_view`` kept every family, the count
        # rule and the one-hour TTL of the cohort page, so event and
        # knowledge-base writes and every registration re-missed it within
        # the TTL without a logged invalidation (intake 769f237b).
        resolved_view = _resolved_view_path(request)
        store_view = store_view_path(request, resolved_view)
        if store_view is None or store_view not in CACHEABLE_VIEWS:
            return response
        match = getattr(request, "resolver_match", None)
        store_kwargs = getattr(match, "kwargs", None)
        original_query = request.META.get("QUERY_STRING", "")
        raw_store = _canonical_raw_query(store_view, original_query)
        if raw_store is None:
            return response
        store_key = _page_key(store_view, request.path_info, raw_store)
        families = view_families(store_view, store_kwargs)
        ttl = view_ttl(store_view)
        if getattr(response, COUNT_FREE_RESPONSE_ATTR, False):
            # No count on the page can still move (a past event, a person with
            # only past events): it changes only with a content write, which
            # bumps its generation, so it is kept as long as the edge keeps it
            # (intake fa3ac061: past events lived an hour here, a day there).
            ttl = max(ttl, RELEASE_STABLE_PAGE_TTL_SECONDS)
        ttl_cap = getattr(request, PAGE_TTL_CAP_ATTR, None)
        if isinstance(ttl_cap, int):
            ttl = min(ttl, ttl_cap)
        if (transition_at := getattr(response, PAGE_TRANSITION_AT_ATTR, None)) is not None:
            ttl = min(ttl, int(transition_at - _clock()))
        if not request.META.get("CSRF_COOKIE_USED") and not session_written and ttl > 0:
            store_response(
                store_key,
                response,
                families=families,
                dependencies=getattr(request, PAGE_DEPENDENCIES_ATTR, None),
                ttl=ttl,
                recent_path=_recent_path_visit(request),
            )
        return response

    def _render_with_transition(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        if (transition_at := getattr(request, PAGE_TRANSITION_AT_ATTR, None)) is not None:
            setattr(response, PAGE_TRANSITION_AT_ATTR, transition_at)
        return response

    def _render_canonical(self, request: HttpRequest) -> HttpResponse:
        """Run the view; without the parameters it never reads, when there were any.

        The stored bytes must be the canonical page's: a sign-in link built
        from ``get_full_path()`` must not carry one visitor's ``utm_source``
        into everyone's copy.  The original query is restored for the outer
        middleware (response policy, access log) on the way out.
        """

        canonical = getattr(request, _CANONICAL_QUERY_ATTR, None)
        if canonical is None:
            return self._render_with_transition(request)
        original = request.META.get("QUERY_STRING", "")
        request.META["QUERY_STRING"] = canonical
        request.__dict__.pop("GET", None)
        try:
            return self._render_with_transition(request)
        finally:
            request.META["QUERY_STRING"] = original
            request.__dict__.pop("GET", None)
