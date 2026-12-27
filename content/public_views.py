from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import wraps
from io import BytesIO
from typing import Any, cast
from urllib.parse import urlencode
from xml.sax.saxutils import escape as xml_escape

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.http import (
    FileResponse,
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseNotAllowed,
    HttpResponseNotModified,
    HttpResponsePermanentRedirect,
    HttpResponseRedirect,
    JsonResponse,
)
from django.http.response import HttpResponseBase
from django.shortcuts import render
from django.utils import timezone
from django.utils.functional import SimpleLazyObject
from django.utils.http import parse_etags
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_safe

from core.breadcrumbs import Trail, trail
from core.cache_policy import PUBLIC_SHORT_CACHE_CONTROL, request_query_keys
from core.home_content import wiki_graph as home_wiki_graph
from core.middleware import mark_cookie_independent
from core.runtime_config import get_str_setting
from core.schema_ids import ALEXEY_PATH, alexey_person_fields
from core.sensitive_query import has_sensitive_query_key
from core.shared_public_cache import shared_public_value
from course_management.observability import record_event
from courses.models import (
    Cohort,
    CohortSharedModule,
    Course,
    ProjectSubmission,
    SharedCurriculum,
    SharedLesson,
    SharedModule,
)
from events import registration as _event_registration
from events.cohorts import attendee_qna_link, public_qna_link
from events.identity import (
    MAX_PUBLIC_ID,
    EventIdentityNotFound,
    canonical_detail_path,
    merged_canonical_path,
    redirect_for_supplied_slug,
    resolve_public_id,
)
from events.lifecycle import accepts_registrations, is_published
from events.past_archive import past_event_ids, past_event_records
from events.qna_links import render_native_qna_links
from events.queries import (
    event_public_record,
    public_event_series_for_sitemap,
    published_event_records,
    speaker_titles_by_short,
)

from . import catalogue, legacy_redirects, media_variants, wiki_content, wiki_reader
from . import wiki_hub as wiki_hub_content
from .article_content import shared_article_view
from .book_content import book_page_composition, book_page_composition_at
from .docs_reader import docs_pages
from .event_content import (
    decorate_event_record,
    event_date_groups,
    event_groups,
)
from .event_page_values import (
    ended_event_page,
    ended_event_qna_link,
    event_series_page_data,
    events_upcoming_hub_data,
    live_event_page,
)
from .faq_data import faq_courses
from .media_store import (
    MediaStore,
    MediaStoreError,
    media_store,
    read_media_object,
    read_media_object_cached,
    record_checksum,
    record_filename,
    record_key,
)
from .pagination import (
    PublicPagination,
    paginate_public_request,
    pagination_title,
    public_page_url,
)
from .person_social import (
    shared_person_social_card,
    social_public_path,
)
from .podcast_content import (
    PlatformLink,
    detail_episode,
    detail_navigation,
    episode_view,
    link_topics,
    podcast_platform_links,
    podcast_seasons,
    related_episodes,
    transcript_episode,
    transcript_text,
)
from .podcast_hub import (
    HUB_LISTEN_ORDER,
    episode_date,
    event_episodes,
    guest_cards,
    hub_episodes,
    hub_season,
    podcast_season_path,
    transcript_minutes,
)
from .podcast_routes import podcast_season_canonical_path
from .public_prefetch import prefetch_public_stamps
from .public_query import article_page_record, selector_query
from .review_views import SLACK_PUBLIC_PATH
from .sitemap_contract import EXPECTED_SITEMAP_LOCATIONS
from .social_images import subjects as social_subjects
from .topic_reading import articles_citing, topic_reading
from .wiki_content import WIKI_ASSET_ROOT

WIKI_SPECIAL_CATEGORIES = {
    "guides": "guide",
    "comparisons": "comparison",
    "roadmaps": "roadmap",
    "transitions": "transition",
    "how-tos": "how-to",
}
# `/events?filter=past[&page=N]` is the one legacy spelling that still redirects into the
# archive, so the hub keeps a parser for it.  The archive itself no longer has a parser of
# its own: past events, books and the Wiki catalogue all read `content.pagination`.
EVENT_PAST_PAGE_QUERY = re.compile(r"filter=past(?:&page=([1-9][0-9]{0,2}))?\Z", re.ASCII)
EVENT_FILTER_SELECTORS = frozenset({"filter", "page"})


def _canonical(path: str) -> str:
    return f"{get_str_setting('site.origin.canonical')}{path}"


def _section_card(path: str) -> str:
    """The page-card key (``social_images.subjects.PAGES``) of a public path."""

    for prefix, key in (("/events", "events"), ("/podcast", "podcast"), ("/blog", "blog")):
        if path == prefix or path.startswith((f"{prefix}/", f"{prefix}?")):
            return key
    return "home"


def _json_ld(
    entity: dict,
    breadcrumbs: Trail | None = None,
    *,
    extra: tuple[dict, ...] = (),
) -> str:
    """Serialise one page's entity graph, and its trail when it has one.

    The trail is the same ``core.breadcrumbs.Trail`` the page draws with
    ``{% breadcrumbs %}``, so the published ``BreadcrumbList`` and the visible
    crumbs cannot say different things: the levels are declared once, in the
    view, and the site root is added here and only here.
    """

    graph = [{"@id": entity["url"], **entity}]
    graph.extend(extra)
    if breadcrumbs is not None:
        graph.append(
            {
                "@type": "BreadcrumbList",
                "itemListElement": [
                    {
                        "@type": "ListItem",
                        "position": position,
                        "name": name,
                        "item": _canonical(path),
                    }
                    for position, (name, path) in enumerate(breadcrumbs.published_items(), start=1)
                ],
            }
        )
    return json.dumps(
        {"@context": "https://schema.org", "@graph": graph},
        ensure_ascii=False,
        sort_keys=True,
    ).replace("<", "\\u003c")


def _no_store(response: HttpResponse) -> HttpResponse:
    response["Cache-Control"] = "no-store, max-age=0"
    return response


@csrf_exempt
def permanent_public_redirect(
    request: HttpRequest, *, target: str, preserve_query: bool = True
) -> HttpResponse:
    """Serve one explicit public redirect with a bounded unsafe-method response.

    Public aliases are safe read-only routes.  Handling the method boundary here (instead of
    relying on ``require_safe``) lets the response policy reject unsafe requests before any
    redirect work and attach the required no-store cache directive.

    A credential-shaped query key gets the same bounded treatment: the raw query is never
    copied into a publicly cacheable ``Location``, and the refusal itself is stored nowhere
    that could later hand the credential back.
    """

    if request.method not in {"GET", "HEAD"}:
        return _no_store(HttpResponseNotAllowed(("GET", "HEAD")))
    if has_sensitive_query_key(request):
        return _no_store(HttpResponse("Invalid request.", status=400, content_type="text/plain"))
    query = request.META.get("QUERY_STRING", "") if preserve_query else ""
    response = HttpResponsePermanentRedirect(f"{target}?{query}" if query else target)
    response["Cache-Control"] = PUBLIC_SHORT_CACHE_CONTROL
    return response


@csrf_exempt
def _retired_address_redirect(request: HttpRequest, target: str | None) -> HttpResponse:
    """One permanent hop from a retired address (``content.legacy_redirects``), or 404."""

    if target is None:
        raise Http404
    return permanent_public_redirect(request, target=target)


def _article_path(slug: str) -> str | None:
    record = catalogue.article(slug)
    return str(record["public_path"]) if record is not None else None


def _person_path(slug: str) -> str | None:
    record = catalogue.person(slug)
    return str(record["public_path"]) if record is not None else None


def _book_path_at(public_path: str) -> str | None:
    record = catalogue.book_at(public_path)
    return str(record["public_path"]) if record is not None else None


def editorial_detail_alias_redirect(
    request: HttpRequest,
    *,
    collection: str,
    slug: str,
) -> HttpResponse:
    """Redirect an existing editorial alias to its database-recorded canonical."""

    if request.method not in {"GET", "HEAD"}:
        return _no_store(HttpResponseNotAllowed(("GET", "HEAD")))
    resolver = {
        "article": catalogue.article,
        # A book's public slug is not its source slug (the week date is dropped),
        # so its bare alias resolves by the canonical address it shortens.
        "book": lambda public_slug: catalogue.book_at(f"/books/{public_slug}.html"),
        "person": catalogue.person,
    }[collection]
    record = resolver(slug.removesuffix("/").removesuffix(".html"))
    if record is None:
        raise Http404
    target = record["public_path"]
    clean_alias = target.removesuffix(".html")
    if request.path_info not in {clean_alias, f"{clean_alias}/", f"{target}/"}:
        raise Http404
    return permanent_public_redirect(request, target=target)


_PODWIKI_EXACT_REDIRECTS = {
    "": "/wiki",
    "wiki": "/wiki",
    "course-wiki": "/wiki",
    "search": "/wiki",
    "graph": "/wiki/graph",
    "graph.html": "/wiki/graph",
    "graph/graph.json": "/wiki/graph/graph.json",
    "search/search-corpus.json": "/wiki/search-corpus.json",
    "feed.xml": "/wiki/feed.xml",
    "sitemap.xml": "/wiki/sitemap.xml",
    "robots.txt": "/wiki/robots.txt",
    "special-pages": "/wiki/special-pages",
    **{
        key: f"/wiki/special-pages/{category}"
        for category in WIKI_SPECIAL_CATEGORIES
        for key in (category, f"{category}-page")
    },
}

_PODWIKI_WIKI_PREFIXES = (
    "wiki/",
    "course-wiki/",
    *(f"{category}/" for category in WIKI_SPECIAL_CATEGORIES),
)


def _podwiki_podcast_target(slug: str) -> str | None:
    """Resolve a legacy ``/podwiki/podcasts/<slug>`` to its canonical episode path."""

    if not slug:
        return None
    record = catalogue.podcast(slug)
    if record is not None:
        return str(record["public_path"])
    for candidate in catalogue.podcasts():
        public_tail = str(candidate["public_path"]).rsplit("/", 1)[-1].split("-", 1)[-1]
        if public_tail == slug:
            return str(candidate["public_path"])
    return legacy_redirects.PODCAST_ALIASES.get(slug)


def _podwiki_archive_target(normalized: str) -> str | None:
    """The archive address of a retired page that only the archive still holds.

    The course-wiki notes and the agent skill page were never imported as
    native pages; the GitHub Pages archive publishes them and canonicalizes
    each to itself, so a redirect there is exact and not circular.  Only a
    path the synced inventory names redirects: the route never sends a reader
    to an address nobody verified, and never fetches one to find out.
    """

    inventory = catalogue.wiki_course_archive()
    origin = inventory.get("archive_origin")
    if not isinstance(origin, str) or not origin:
        return None
    if normalized.startswith("course-wiki/"):
        slug = normalized.removeprefix("course-wiki/")
        if slug in inventory.get("course_wiki", ()):
            return f"{origin}/course-wiki/{slug}/"
    elif normalized in inventory.get("pages", ()):
        return f"{origin}/{normalized}/"
    return None


def _podwiki_course_target(slug: str) -> str | None:
    """Resolve a legacy ``/podwiki/course-wiki/<slug>`` to its real equivalent.

    A note the companion archive published answers at its archive page: that
    is the exact article, whereas a wiki page or course landing page that
    merely shares the slug is a different document (the course note on ``dbt``
    is not the podcast wiki's ``dbt`` guide).  A slug the archive never
    published falls back to a wiki page or visible course family that owns it,
    and anything else is a real 404 -- never a generic hub redirect.
    """

    if not slug:
        return None
    archived = _podwiki_archive_target(f"course-wiki/{slug}")
    if archived is not None:
        return archived
    page = wiki_reader.wiki_page(slug)
    if page is not None:
        return str(page["public_path"])
    if Course.objects.filter(slug=slug, visible=True).exists():
        return f"/courses/{slug}"
    return None


def _podwiki_target(normalized: str) -> str | None:
    """Resolve a normalized ``/podwiki/<rest>`` path to its canonical target.

    Every branch returns the exact equivalent the database publishes, or
    ``None`` when no equivalent exists.  A retired page without an equivalent
    is a real 404: the generic ``/wiki`` hub is a hub, not an equivalent, and
    is never returned as one.
    """

    exact = _PODWIKI_EXACT_REDIRECTS.get(normalized)
    if exact is not None:
        return exact
    if normalized.startswith("special-pages/"):
        category = normalized.removeprefix("special-pages/")
        return (
            f"/wiki/special-pages/{category}"
            if category in WIKI_SPECIAL_CATEGORIES
            else "/wiki/special-pages"
        )
    if normalized.startswith("podcasts/"):
        return _podwiki_podcast_target(normalized.removeprefix("podcasts/"))
    if normalized.startswith("course-wiki/"):
        return _podwiki_course_target(normalized.removeprefix("course-wiki/"))
    if normalized.startswith("people/"):
        slug = normalized.removeprefix("people/").removesuffix(".html")
        record = catalogue.person(slug) if slug else None
        return str(record["public_path"]) if record is not None else None
    if normalized.startswith("books/"):
        slug = normalized.removeprefix("books/").removesuffix(".html")
        record = catalogue.book(slug) if slug else None
        if record is None and slug:
            record = catalogue.book_at(f"/books/{slug}.html")
        return str(record["public_path"]) if record is not None else None
    if normalized.startswith("skills/"):
        return _podwiki_archive_target(normalized)
    slug = normalized
    for prefix in _PODWIKI_WIKI_PREFIXES:
        if normalized.startswith(prefix):
            slug = normalized.removeprefix(prefix)
            break
    page = wiki_reader.wiki_page(slug) if slug else None
    if page is not None:
        return str(page["public_path"])
    return legacy_redirects.PODWIKI_RETIRED_PAGES.get(normalized)


@csrf_exempt
def podwiki_redirect(request: HttpRequest, rest: str = "") -> HttpResponse:
    """Redirect a legacy ``/podwiki/*`` URL to its real equivalent, or 404."""

    if request.method not in {"GET", "HEAD"}:
        return _no_store(HttpResponseNotAllowed(("GET", "HEAD")))
    normalized = rest.strip("/")
    target = _podwiki_target(normalized)
    if target is None:
        raise Http404
    # The archive is another host: its address takes no query from this one.
    return permanent_public_redirect(
        request, target=target, preserve_query=not target.startswith("https://")
    )


@require_safe
def legacy_events_redirect(request: HttpRequest) -> HttpResponse:
    """Redirect the legacy event hub directly to its canonical filter path."""

    if request.GET.get("filter") == "past" and len(request.GET) == 1:
        return permanent_public_redirect(request, target="/events/past", preserve_query=False)
    return permanent_public_redirect(request, target="/events")


def _consume_prefetched_site_chrome() -> None:
    """Warm process-local chrome caches from prefetched shared entries before ``render()``.

    ``prefetch_public_stamps`` batches ``site-announcement`` and
    ``site-primary-navigation`` into the initial stamp ``get_many``.  Consuming
    those prefetched entries into their process-local caches here keeps
    ``core.context_processors.site_context`` from issuing a second ``get_many``
    inside ``render_ms``.
    """

    try:
        from core.request_cache import current_memo
    except Exception:
        return
    memo = current_memo()
    if memo is None or not memo.get("core.ttl_cache:prefetched"):
        return
    try:
        from core.site_settings import public_announcement

        public_announcement()
    except Exception:
        pass
    try:
        from core.navigation import public_primary_navigation

        public_primary_navigation()
    except Exception:
        pass


def _site_chrome_holds_locally() -> bool:
    """Whether header chrome would need no Redis round trip (both Monotonics held)."""

    try:
        from core.navigation import navigation_shared_read
        from core.site_settings import announcement_shared_read
    except Exception:
        return False
    try:
        return announcement_shared_read() is None and navigation_shared_read() is None
    except Exception:
        return False


def _person_warm_locally(slug: str) -> bool:
    """Whether the person render needs no stamp batch (profile + chrome held)."""

    try:
        from content.person_content import person_view_holds_locally
    except Exception:
        return False
    try:
        return bool(person_view_holds_locally(slug)) and _site_chrome_holds_locally()
    except Exception:
        return False


def _render(
    request: HttpRequest,
    template: str,
    *,
    path: str,
    title: str,
    description: str,
    context: dict | None = None,
) -> HttpResponse:
    page_context = {
        "canonical_url": _canonical(path),
        "seo_title": title,
        "seo_description": description,
        **(context or {}),
    }
    # Every wiki surface carries the wiki social card, including a catalogue page
    # beyond the first — `/wiki?page=6` is the same surface as `/wiki`.
    if path == "/wiki" or path.startswith(("/wiki/", "/wiki?")):
        page_context["og_image_url"] = _canonical("/wiki/assets/og-default.png")
    elif not page_context.get("og_image_url"):
        # A page without a picture of its own previews as its section's in-app
        # card (``content.social_images``): the events, podcast or blog card,
        # else the site's default (home) card.
        # A path: ``{% social_image %}`` makes it absolute from the canonical
        # URL, and a page card reads no database, so this costs no query.
        key = _section_card(path)
        card = social_subjects.page_card(key)
        page_context["og_image_url"] = (
            social_subjects.image_path("page", key, card.digest()) if card else ""
        )
    _consume_prefetched_site_chrome()
    return render(
        request,
        template,
        page_context,
    )


def _pagination_context(pagination: PublicPagination) -> dict:
    """The context a paginated catalogue adds: the controls and the head relations.

    `previous_url`/`next_url` are the absolute canonical URLs the head's `rel=prev`
    and `rel=next` publish, which is the same pair of keys the podcast hub's season
    navigation already uses.  The visible controls read `pagination` itself.
    """

    return {
        "pagination": pagination,
        "previous_url": _canonical(pagination.previous_url) if pagination.previous_url else "",
        "next_url": _canonical(pagination.next_url) if pagination.next_url else "",
    }


def _public_not_found(request: HttpRequest) -> HttpResponse:
    response = render(request, "404.html", status=404)
    response["Cache-Control"] = "max-age=0"
    return response


def _public_event_route(view):
    """Apply the event route method and anonymous error cache contract.

    ``require_safe`` raises a response before a view can classify the unsafe request, and Django's
    default 404 handler does not know that an event path is a public cacheable miss.  Event routes
    therefore use this small explicit boundary: read-only methods are allowed, unsafe methods are
    no-store 405s, and identity/alias misses become bounded public 404s.
    """

    @wraps(view)
    def wrapped(request: HttpRequest, *args, **kwargs) -> HttpResponse:
        if request.method not in {"GET", "HEAD"}:
            return _no_store(HttpResponseNotAllowed(("GET", "HEAD")))
        try:
            response = view(request, *args, **kwargs)
        except Http404:
            response = _public_not_found(request)
        # Redirect aliases preserve their raw query under the explicit redirect cache policy.
        # A terminal detail/error carrying any query is not a query-keyed public object.
        if request.META.get("QUERY_STRING", "") and response.status_code != 301:
            return _no_store(response)
        return response

    return csrf_exempt(wrapped)


@csrf_exempt
def events(request: HttpRequest) -> HttpResponse:
    if request.method not in {"GET", "HEAD"}:
        return _no_store(HttpResponseNotAllowed(("GET", "HEAD")))

    raw_query = selector_query(
        request.META.get("QUERY_STRING", ""), selectors=EVENT_FILTER_SELECTORS
    )
    if raw_query is None:
        return _no_store(HttpResponseBadRequest("Bad request."))
    if raw_query:
        match = EVENT_PAST_PAGE_QUERY.fullmatch(raw_query)
        if match is None:
            return _no_store(HttpResponseBadRequest("Bad request."))
        page_number = int(match.group(1) or "1")
        target = public_page_url("/events/past", page_number)
        return permanent_public_redirect(request, target=target, preserve_query=False)
    return _render_events(request, pagination=None)


@csrf_exempt
def events_past(request: HttpRequest) -> HttpResponse:
    """The past-events archive, on the shared public paginator (issues #177, #178).

    The archive owns its order and its date grouping; it owns nothing about pages.
    The deterministic recent sequence is sliced first and grouped afterwards, so a
    local date that spans the boundary appears as a heading on both pages while every
    event still appears exactly once.
    """

    current = timezone.now()
    prefetch_public_stamps()
    ids = cast(Sequence[int], SimpleLazyObject(lambda: past_event_ids(current)))
    pagination = paginate_public_request(
        request,
        ids,
        clean_base_path="/events/past",
        catalogue_label="Past event pages",
    )
    if isinstance(pagination, HttpResponse):
        return pagination
    return _render_events(request, pagination=pagination, now=current)


def _with_episodes(events: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each past podcast event with the published episode it recorded, if any.

    One index (``content.podcast_hub.event_episodes``) serves a whole page of
    cards; an event still to come never links an episode.
    """

    event_list = list(events)
    if not event_list or not any(event.get("has_started") for event in event_list):
        return event_list
    episodes = event_episodes()
    return [
        {**event, "episode": episodes.get(str(event.get("identity_id", "")))}
        if event.get("has_started")
        else event
        for event in event_list
    ]


def _render_events(
    request: HttpRequest,
    *,
    pagination: PublicPagination[int] | None,
    now: datetime | None = None,
) -> HttpResponse:
    prefetch_public_stamps()
    past = pagination is not None
    if pagination is not None:
        page_events = [
            decorate_event_record(record, now) for record in past_event_records(pagination.items)
        ]
        timeline_groups = event_date_groups(
            _with_episodes(event for event in page_events if event["has_started"]),
            descending=True,
            now=now,
        )
        canonical_path = pagination.canonical_path
        title = pagination_title("Past events", pagination.page_number)
        extra_context = _pagination_context(pagination)
        count = pagination.total_items
        sponsors_ctx: tuple[Any, ...] = ()
    else:
        hub = events_upcoming_hub_data()
        timeline_groups = hub["upcoming_groups"]
        sponsors_ctx = hub["events_hub_sponsors"]
        canonical_path = "/events"
        title = "Events — DataTalks.Club"
        extra_context = {}
        count = len(hub["upcoming"])

    response = _render(
        request,
        "public/events.html",
        path=canonical_path,
        title=title,
        description=(
            "Join our data science events including webinars, live podcasts, workshops, and "
            "conferences. Connect with experts and learn about the latest trends in data, ML, "
            "and AI."
        ),
        context={
            "timeline_groups": timeline_groups,
            "event_mode": "past" if past else "upcoming",
            "is_past_events": past,
            "upcoming_path": "/events",
            "past_path": "/events/past",
            "count": count,
            "events_hub_sponsors": sponsors_ctx,
            **extra_context,
        },
    )
    # Anonymous event catalogues are public but query-bounded.  Keep browser revalidation
    # explicit; ResponsePolicyMiddleware still overrides this for authenticated requests.
    response["Cache-Control"] = "max-age=0, must-revalidate"
    return response


@_public_event_route
def event_series_slash_redirect(request: HttpRequest, slug: str) -> HttpResponse:
    return permanent_public_redirect(request, target=f"/events/series/{slug}")


def _series_seo_description(series: Any, count: int) -> str:
    raw = str(series.description or "").strip()
    if raw:
        plain = re.sub(r"[#*_`>\[\]()]+", " ", raw)
        plain = re.sub(r"\s+", " ", plain).strip()
        if len(plain) > 158:
            plain = plain[:157].rstrip(" ,;:") + "…"
        if plain:
            return plain
    noun = "session" if count == 1 else "sessions"
    return f"{series.name} — free live event series at DataTalks.Club ({count} {noun})."


def _series_course(series) -> dict[str, str] | None:
    """The course cohort a course series belongs to, for its back-link.

    Read from the authoritative ``CohortSignupEvents`` series -> cohort binding,
    so a series whose events were discovered by content (no EventCohort rows)
    still links back to its course.
    """

    from django.urls import reverse

    from event_registrants.models import CohortSignupEvents

    binding = (
        CohortSignupEvents.objects.filter(event_series=series)
        .select_related("cohort__course")
        .order_by("pk")
        .first()
    )
    if binding is None:
        return None
    cohort = binding.cohort
    return {
        "title": cohort.title
        if cohort.course.title in cohort.title
        else f"{cohort.course.title} {cohort.title}",
        "url": reverse("cohort", args=(cohort.course.slug, cohort.identifier)),
    }


@_public_event_route
def event_series_detail(request: HttpRequest, slug: str) -> HttpResponse:
    prefetch_public_stamps()
    data = event_series_page_data(slug)
    if data is None:
        raise Http404("Event series not found.")
    series = data["series"]
    raw_records = data["raw_records"]
    episodes_by_id = data["episodes_by_id"]

    current = timezone.now()
    if timezone.is_naive(current):
        current = timezone.make_aware(current)

    decorated = [decorate_event_record(raw, now=current) for raw in raw_records]
    upcoming = [item for item in decorated if not item["has_started"]]
    past = [item for item in decorated if item["has_started"]]
    upcoming.sort(key=lambda item: (item["starts_at_value"], item["title"].casefold()))
    past.sort(key=lambda item: (item["starts_at_value"], item["title"].casefold()), reverse=True)

    upcoming_groups = event_date_groups(upcoming, now=current) if upcoming else ()
    if past:
        past_with_episodes = [
            {**event, "episode": episodes_by_id.get(str(event.get("identity_id", "")))}
            for event in past
        ]
        past_groups = event_date_groups(past_with_episodes, descending=True, now=current)
    else:
        past_groups = ()

    canonical_path = f"/events/series/{series.slug}"
    seo_description = data["seo_description"]

    # The shared registration modal: a signed-out visitor gets the social
    # logins and the email form (the page stays free of CSRF cookies, the
    # token is minted lazily on provider click); a signed-in visitor's
    # one-click form comes from the series_signup tag in the template.
    series_login_providers: list[dict[str, str]] = []
    series_register_form = None
    if not request.user.is_authenticated:
        from accounts.views.login import get_available_providers

        try:
            series_login_providers = list(get_available_providers(canonical_path))
        except Exception:
            series_login_providers = []
        series_register_form = event_signup_form(
            {},
            asks_newsletter=True,
            newsletter_required=_newsletter_consent_required(),
            outcome=request.GET.get("registered", ""),
        )

    response = _render(
        request,
        "public/event_series.html",
        path=canonical_path,
        title=f"{series.name} — DataTalks.Club",
        description=seo_description,
        context={
            "series": series,
            "series_course": data["series_course"],
            "series_login_providers": series_login_providers,
            "series_register_form": series_register_form,
            "series_register_outcome": request.GET.get("registered", ""),
            "schedule_label": data["schedule_label"],
            "upcoming_groups": upcoming_groups,
            "past_groups": past_groups,
            "upcoming_count": len(upcoming),
            "past_count": len(past),
            "total_count": len(decorated),
            "next_upcoming_event": upcoming[0] if upcoming else None,
            "is_noindex": series.is_hidden,
            "og_image_url": data["og_image_url"],
            "structured_data": data["structured_data"],
        },
    )
    if series.is_hidden:
        response["X-Robots-Tag"] = "noindex, nofollow"
    response["Cache-Control"] = "max-age=0, must-revalidate"
    return response


def _event_page_record(identity) -> tuple[dict, str]:
    """The event's catalogue record as its page shows it, and ``past``/``upcoming``/``""``."""

    try:
        projected = event_public_record(identity)
    except EventIdentityNotFound as exc:
        raise Http404 from exc
    grouped = event_groups()
    event = next(
        (
            {**item}
            for item in (*grouped.upcoming, *grouped.recent)
            if item.get("identity_id") == str(identity.content_id)
        ),
        None,
    )
    if event is None:
        event = {**decorate_event_record(projected), "identity_id": str(identity.content_id)}
    event["public_path"] = canonical_detail_path(identity)
    # The page states whether the event has happened in a word, using the same split the
    # events index draws its rows from.  An event the grouped catalogue cannot place —
    # the projected fallback record above — reports no state rather than an invented one.
    if any(item.get("identity_id") == str(identity.content_id) for item in grouped.recent):
        event_state = "past"
    elif any(item.get("identity_id") == str(identity.content_id) for item in grouped.upcoming):
        event_state = "upcoming"
    elif "has_started" in event:
        event_state = "past" if event["has_started"] else "upcoming"
    else:
        event_state = ""
    return event, event_state


#: Process-local copy of the viewer-independent event bundle (5 s, same bound
#: as the catalogue Tiered locals): a warm render in this worker reuses the
#: composed parts with no Redis round trip, so a warm signed-in render is
#: identity + seat (``<=2`` app cache ops for stamps/chrome skipped) instead
#: of stamps + generation + bundle.  Cleared on any events/content write in
#: this worker (see ``core.page_cache.invalidate_anonymous_page_cache`` and
#: the ``invalidated_by_apps`` below), so an edit is visible on the next
#: request in the same worker; other workers hold it at most 5 s.
_EVENT_BUNDLE_LOCAL_TTL_SECONDS = 5.0

_EVENT_BUNDLE_LOCAL_CACHE: Any = None

#: Apps whose writes change the event bundle (event rows, hosts, catalogue
#: records, cohort chips, registrations).  The TTL hook clears this worker's
#: copy on ``post_save``/``post_delete``; the page-cache invalidation clears
#: it again on commit.
_EVENT_BUNDLE_INVALIDATED_BY_APPS = frozenset(
    {
        "events",
        "content",
        "event_registrants",
        "courses",
        "cb_events",
        "cb_content_sync",
    }
)


def _shared_cache_enabled() -> bool:
    """Whether the shared public cache (and its process-local front) is on."""

    try:
        from django.conf import settings

        return bool(getattr(settings, "ANONYMOUS_PAGE_CACHE_ENABLED", False))
    except Exception:
        return False


def _event_bundle_local() -> Any:
    """The process-local event-bundle cache, created on first use (test-clearable)."""

    from core.ttl_cache import MonotonicTTLCache

    global _EVENT_BUNDLE_LOCAL_CACHE  # noqa: PLW0603
    if _EVENT_BUNDLE_LOCAL_CACHE is None:
        _EVENT_BUNDLE_LOCAL_CACHE = MonotonicTTLCache[str, Any](
            ttl_seconds=_EVENT_BUNDLE_LOCAL_TTL_SECONDS,
            invalidated_by_apps=_EVENT_BUNDLE_INVALIDATED_BY_APPS,
        )
    return _EVENT_BUNDLE_LOCAL_CACHE


def clear_event_bundle_local() -> None:
    """Drop this worker's event-bundle copy (called on content writes)."""

    try:
        if _EVENT_BUNDLE_LOCAL_CACHE is not None:
            _EVENT_BUNDLE_LOCAL_CACHE.clear()
    except Exception:
        pass


def _event_bundle_key(identity: Any, event_id: str) -> str:
    """Local key for the bundle: identity + lifecycle state (no Redis, just time)."""

    try:
        from django.utils import timezone

        from events.lifecycle import has_ended, time_status

        now = timezone.now()
        if has_ended(identity.start_datetime, identity.end_datetime):
            state = "ended"
        else:
            state = str(time_status(identity.start_datetime, identity.end_datetime, now))
    except Exception:
        state = ""
    return f"{identity.pk}:{event_id}:{state}"


def _event_bundle_holds_locally(identity: Any, event_id: str) -> bool:
    """Whether this worker already holds the composed bundle (no Redis needed)."""

    if not _shared_cache_enabled():
        return False
    try:
        return _event_bundle_local().holds(_event_bundle_key(identity, event_id))
    except Exception:
        return False


def _get_event_parts(identity: Any, event_id: str) -> dict[str, Any]:
    """Viewer-independent parts, from the process-local copy when warm."""

    if not _shared_cache_enabled():
        parts = ended_event_page(identity, event_id)
        if parts is None:
            parts = live_event_page(identity, event_id)
        return parts
    try:
        local = _event_bundle_local()
        key = _event_bundle_key(identity, event_id)
        if local.holds(key):
            cached = local.get_or_compute(key, lambda: None)  # type: ignore[arg-type]
            if cached is not None:
                return cached  # type: ignore[no-any-return]
    except Exception:
        local = None
        key = ""
    parts = ended_event_page(identity, event_id)
    if parts is None:
        parts = live_event_page(identity, event_id)
    if local is not None and key:
        try:
            local.get_or_compute(key, lambda: parts)
        except Exception:
            pass
    return parts


def _event_warm_locally(identity: Any, event_id: str) -> bool:
    """Whether the event render needs no stamp batch (bundle + chrome held)."""

    try:
        return _event_bundle_holds_locally(identity, event_id) and _site_chrome_holds_locally()
    except Exception:
        return False


@_public_event_route
def event_detail(request: HttpRequest, event_id: str, slug: str) -> HttpResponse:
    from django.urls import reverse

    from content.public_prefetch import prefetch_public_stamps
    from events.stream_location import effective_location

    try:
        identity = resolve_public_id(event_id)
        redirect_path = redirect_for_supplied_slug(identity, slug)
    except EventIdentityNotFound as exc:
        merged_path = merged_canonical_path(event_id)
        if merged_path is None:
            raise Http404 from exc
        return permanent_public_redirect(request, target=merged_path)
    if redirect_path is not None:
        return permanent_public_redirect(request, target=redirect_path)
    if not is_published(identity):
        raise Http404
    # Warm in this worker (bundle + site chrome held locally): skip the stamp
    # batch so a warm signed-in render pays no Redis round trip for stamps.
    # Cold (bundle miss or chrome miss) batches stamps + chrome once before
    # the shared read, as before: the builders reuse it on a miss and the
    # render reuses it for the header.
    if not _event_warm_locally(identity, event_id):
        prefetch_public_stamps(event_detail=True)
    # Both lifecycle paths share their public composition across viewers. The
    # process-local copy serves warm renders with no shared read.
    parts = _get_event_parts(identity, event_id)
    try:
        from events.lifecycle import has_ended as _has_ended

        ended = bool(_has_ended(identity.start_datetime, identity.end_datetime))
    except Exception:
        ended = parts.get("event_state") == "past"
    event_state = parts["event_state"]
    signed_in = request.user.is_authenticated
    studio_url = ""
    if signed_in and request.user.is_staff:
        from studio.auth import has_studio_capability

        if has_studio_capability(request, "events.identity.detail"):
            studio_url = reverse("studio:event-identity-detail", args=[identity.content_id])
    event = {**parts["event"]}
    # The registration card: a signed-in member's is rendered here (their
    # pages never reach the shared cache); a signed-out browser's own state is
    # loaded from ``event_registration_card`` so this page stays the same for
    # every signed-out visitor (intake 7e1c92f6).
    card = _registration_card_context(request, identity, event, event_state, personal=signed_in)
    event_registration_count_url = ""
    if event_state == "upcoming":
        event_registration_count_url = reverse("public-event-registration-count", args=[event_id])
    join_url = ""
    join_destination = ""
    if not ended and identity.platform != "in_person":
        join_url = reverse("public-event-join", args=[event_id])
        if not event.get("online_on_zoom"):
            join_destination = effective_location(identity.location, platform=identity.platform)
    viewer_confirmed = bool(
        card["viewer_registered"]
        or (card["email_registration"] and not card["email_registration"]["pending"])
    )
    show_qna = not ended and (event_state != "upcoming" or viewer_confirmed)
    qna_link = _event_detail_qna(identity, event, user=request.user, ended=ended, show_qna=show_qna)
    qna_url = qna_link.path if qna_link is not None else ""
    shown_event_location = parts["event_location"]
    if (
        shown_event_location
        and shown_event_location.get("url")
        and event_state == "upcoming"
        and not viewer_confirmed
    ):
        shown_event_location = None
    # Past-event YouTube recordings require an account: hide the URL from signed-out
    # visitors (keeping the anonymous cached page free of recording links) and show a
    # sign-in prompt instead.
    has_gated_recording = False
    if ended and not signed_in and event.get("links"):
        visible_links = []
        for link in event["links"]:
            if "youtu" in str(link.get("url") or "").lower():
                has_gated_recording = True
            else:
                visible_links.append(link)
        if has_gated_recording:
            event["links"] = visible_links
    response = _render(
        request,
        "public/event_detail.html",
        path=event["public_path"],
        title=f"{event['title']} — DataTalks.Club Events",
        description=f"{event['type'].title()} on {event['display_time']}.",
        context={
            "event": event,
            # The longer speakers section with biographies only exists when a
            # speaker has one; otherwise the side column's list is the credit.
            "speaker_bios": parts["speaker_bios"],
            "event_state": event_state,
            "event_location": shown_event_location,
            "event_join_url": join_url,
            "event_join_destination": join_destination,
            "episode": parts["episode"],
            "has_gated_recording": has_gated_recording,
            **card,
            "event_registration_count_url": event_registration_count_url,
            "qna_url": qna_url if show_qna else "",
            "qna_shared": bool(qna_link and qna_link.shared),
            "qna_cohort": bool(qna_link and qna_link.cohort_title),
            "event_studio_url": studio_url,
            "og_type": "event",
            "og_image_url": parts["og_image_url"],
            "structured_data": parts["structured_data"],
        },
    )
    if event_state == "past" and not ended:
        # Under way: kept at the origin no longer than before (intake fa3ac061
        # keeps the day-long store to events that are over).
        from core.page_cache import PAGE_CACHE_TTL_SECONDS, PAGE_TTL_CAP_ATTR

        setattr(request, PAGE_TTL_CAP_ATTR, PAGE_CACHE_TTL_SECONDS)
    if event_registration_count_url:
        # Ahead: the page's script replaces the registered count with a fresh
        # one from ``event_registration_count`` on every view, so the stored
        # copy need not re-render on each registration anywhere (production
        # 12 Dec: 145 of 253 event-detail misses in 4 h were the ~25 upcoming
        # pages re-rendered once a registration was 5 minutes old, at 4-6
        # statements each; intake fa3ac061).  It is kept no longer than
        # before, and never past the start, when the page changes its state.
        from core.page_cache import (
            COUNT_FREE_RESPONSE_ATTR,
            PAGE_CACHE_TTL_SECONDS,
            PAGE_TTL_CAP_ATTR,
        )

        ttl = PAGE_CACHE_TTL_SECONDS
        if identity.start_datetime is not None:
            until_start = int((identity.start_datetime - timezone.now()).total_seconds())
            ttl = max(0, min(ttl, until_start))
        setattr(request, PAGE_TTL_CAP_ATTR, ttl)
        setattr(response, COUNT_FREE_RESPONSE_ATTR, True)
    if ended:
        # No registration card on a past event: the edge may keep it for the
        # long quiet window (website.cutover).  Its count no longer moves, so
        # a registration elsewhere does not re-render it either (intake
        # 78b03d11: ~470 past event pages re-rendered every 5 minutes).
        from core.page_cache import COUNT_FREE_RESPONSE_ATTR, QUIET_RESPONSE_ATTR

        setattr(response, QUIET_RESPONSE_ATTR, True)
        setattr(response, COUNT_FREE_RESPONSE_ATTR, True)
    return response


def _event_detail_qna(identity, event: dict, *, user, ended: bool, show_qna: bool):
    description = event["description_html"]
    without_link = render_native_qna_links(description)
    # A legacy description can still link to the room even when the sidebar
    # doesn't. Resolve it only when one of those two places can use it.
    if not show_qna and without_link == description:
        return None
    if user.is_authenticated:
        link = attendee_qna_link(identity, user=user)
    elif ended:
        link = ended_event_qna_link(identity)
    else:
        link = shared_public_value(
            "event-qna-link",
            lambda: public_qna_link(identity),
            parts=(identity.pk,),
            bucket=timezone.now().strftime("%Y-%m-%dT%H:%M"),
            ttl=60,
            prefetch=False,
        )
    if without_link != description:
        event["description_html"] = (
            render_native_qna_links(description, native_path=link.path) if link else without_link
        )
    return link


@require_safe
def event_join(request: HttpRequest, event_id: str) -> HttpResponse:
    """Resolve the current join destination independently of the cached event page."""
    from community_base.events.models import EventRegistration
    from community_base.kernel.access import can_access
    from django.db.models import Q

    from core.security import validate_url
    from events.registration_rules import is_gated
    from events.stream_location import effective_location

    unavailable = _no_store(HttpResponse(status=404))
    try:
        event = resolve_public_id(event_id)
    except EventIdentityNotFound:
        return unavailable
    user = request.user
    if (
        not accepts_registrations(event)
        or event.platform == "in_person"
        or not can_access(user, event)
        or (event.event_series_id is not None and not can_access(user, event.event_series))
    ):
        return unavailable

    zoom = event.platform == "zoom" and bool(event.zoom_join_url)
    if zoom or is_gated(event):
        if user.is_authenticated and user.email:
            confirmed = EventRegistration.objects.filter(
                Q(user=user) | Q(normalized_email=user.email.strip().lower()),
                event=event,
                status=EventRegistration.Status.CONFIRMED,
            ).exists()
        else:
            seat = _remembered_email_registration(request, event)
            confirmed = seat is not None and seat.status == EventRegistration.Status.CONFIRMED
        if not confirmed:
            return unavailable
    destination = (
        event.zoom_join_url if zoom else effective_location(event.location, platform=event.platform)
    )
    try:
        return _no_store(HttpResponseRedirect(validate_url(destination, reject_private=True)))
    except ValueError:
        return unavailable


def _registration_card_context(
    request: HttpRequest, identity, event: dict, event_state: str, *, personal: bool
) -> dict:
    """What ``public/_event_registration_card.html`` needs, for this viewer.

    ``personal=False`` is the card every signed-out visitor shares: it reads
    nothing from the session and names no address, so the page around it may
    be stored in the shared page cache and served to any signed-out browser.
    That page carries ``registration_card_url`` instead, and a browser that
    registered by email (``EVENT_REGISTRATION_MARKER_COOKIE``) loads its own
    card from there.  ``personal=True`` (signed-in members, and that
    fragment) reads the viewer's seat, email registration and one-click
    account offer.
    """

    viewer = request.user
    # A signed-in visitor registers in one click with the account's address, so
    # the card needs to know whether that account already holds a seat.
    viewer_registered = False
    email_registration = None
    if personal and event_state == "upcoming" and viewer.is_authenticated and viewer.email:
        from community_base.events.models import EventRegistration
        from django.db.models import Q

        confirmed = EventRegistration.Status.CONFIRMED
        pending = EventRegistration.Status.PENDING_VERIFICATION
        seats = list(
            EventRegistration.objects.filter(
                Q(user=viewer) | Q(normalized_email=viewer.email.strip().lower()),
                event=identity,
                status__in=(confirmed, pending),
            )
            .order_by("-created_at", "pk")
            .values_list("status", "original_email")
        )
        viewer_registered = any(status == confirmed for status, _ in seats)
        # A confirmed seat takes precedence when the account and its current
        # address match different registrations.
        if not viewer_registered:
            waiting_email = next((email for status, email in seats if status == pending), None)
            if waiting_email is not None:
                email_registration = {"email": waiting_email, "pending": True}
    elif personal and not viewer.is_authenticated:
        from community_base.events.models import EventRegistration

        remembered = _remembered_email_registration(request, identity)
        if remembered is not None and remembered.status in {
            EventRegistration.Status.PENDING_VERIFICATION,
            EventRegistration.Status.CONFIRMED,
        }:
            email_registration = {
                "email": remembered.original_email,
                "pending": remembered.status == EventRegistration.Status.PENDING_VERIFICATION,
            }
            # Just confirmed through the emailed link: offer the one-click
            # account, or, when the address already has one, the login.
            if not email_registration["pending"]:
                grant = _quick_account_grant(request, identity)
                if grant is not None:
                    email_registration["quick_account"] = (
                        "exists"
                        if _account_exists_for_email(str(grant.get("email") or ""))
                        else "offer"
                    )
                elif request.session.get(QUICK_ACCOUNT_EXISTS_SESSION_KEY) == str(identity.pk):
                    email_registration["quick_account"] = "exists"
    # The Zoom join link is private: only a viewer whose seat is confirmed --
    # signed in, or this browser's emailed registration once its link was
    # followed -- gets it, and only while the event is still ahead.
    zoom_join_url = ""
    if (
        event_state == "upcoming"
        and event.get("online_on_zoom")
        and (viewer_registered or (email_registration and not email_registration["pending"]))
    ):
        from django.urls import reverse

        zoom_join_url = reverse("public-event-join", args=[identity.public_id])
    # A referral-gated event states its rule to everyone; a signed-in member
    # also sees their own verified progress and invite link, which never
    # reach the anonymous page cache (signed-in requests bypass it).
    registration_rule = None
    if event_state == "upcoming" and event.get("referral_rule"):
        from events.registration_rules import ReferralRule, rule_prompt

        registration_rule = rule_prompt(ReferralRule(**event["referral_rule"]), viewer)
    # A signed-out visitor can continue directly with Google/GitHub/Slack (CSRF
    # minted lazily on click so the event page stays free of session/CSRF
    # cookies at the edge) or open the sign-in dialog for password sign-in.
    event_sign_in_dialog_url = ""
    registration_card_url = ""
    event_login_providers: list[dict[str, str]] = []
    if event_state == "upcoming" and not viewer.is_authenticated:
        from django.urls import reverse

        from accounts.views.login import get_available_providers

        public_id = str(identity.public_id)
        event_sign_in_dialog_url = reverse("public-event-sign-in-dialog", args=[public_id])
        if not personal:
            registration_card_url = reverse("public-event-registration-card", args=[public_id])
        try:
            event_login_providers = list(get_available_providers(event["public_path"]))
        except Exception:
            event_login_providers = []
    # "Complete your profile" onboarding task (t4430u): a registered member
    # whose profile has no bio yet is pointed at Account settings, where the
    # bio and links live.  The event page itself never asks for them.
    profile_nudge_url = ""
    if event_state == "upcoming" and viewer_registered and personal:
        from courses.models.learner_profile import learner_profile_for

        profile = learner_profile_for(viewer)
        if profile is None or not (profile.about_me or "").strip():
            from django.urls import reverse

            profile_nudge_url = reverse("account_settings")
    return {
        "viewer_registered": viewer_registered,
        "zoom_join_url": zoom_join_url,
        "event_sign_in_dialog_url": event_sign_in_dialog_url,
        "registration_card_url": registration_card_url,
        "event_login_providers": event_login_providers,
        "email_registration": email_registration,
        "profile_nudge_url": profile_nudge_url,
        "registration_rule": registration_rule,
        "account_ready": viewer.is_authenticated
        and request.session.get(QUICK_ACCOUNT_READY_SESSION_KEY) == str(identity.pk),
        "newsletter_invalid": request.GET.get("registered") == "newsletter_required",
        "event_asks_newsletter": (
            event_state == "upcoming"
            and not viewer_registered
            and not email_registration
            and _event_asks_newsletter(viewer)
        ),
        "newsletter_consent_optional": not _newsletter_consent_required(),
        # Email + password sign-in, next to the providers, as on the
        # login page.
        "inline_password_login": True,
    }


#: Session keys a signed-out browser may carry that the event page never reads
#: (reviewed for intake 81894e85 against this view, its template chain and the
#: context processors).  Course pages remember a visitor's cohort per course;
#: an unfinished OAuth sign-in leaves allauth's state for its callback; the
#: course registration panel keeps its form, pending, flash and completed
#: markers; course invite links and cross-sell campaigns remember their source.
#: Since intake 7e1c92f6 the page reads none of the event registration keys
#: either: a signed-out browser's email registration and one-click account
#: offer reach it only through ``event_registration_card``.
_EVENT_PAGE_UNREAD_SESSION_KEYS = frozenset(
    {
        "socialaccount_states",
        "registration_form_data",
        "registration_pending_new",
        "registration_flash",
        "registration_completed",
        "invite_referrers",
        "cross_sell_source",
        "event_email_registrations",
        "event_quick_account",
        "event_quick_account_exists",
        "event_quick_account_ready",
    }
)
_EVENT_PAGE_UNREAD_SESSION_PREFIXES = ("course-context:",)


def event_detail_session_is_neutral(request: HttpRequest, session: Any) -> bool:
    """True when nothing in this signed-out visitor's session changes the event page.

    ``core.page_cache.SESSION_NEUTRAL_VIEWS`` calls this before serving such a
    visitor the anonymous page.  For a signed-out visitor the page reads no
    session value at all (its own registration card is a separate fragment),
    so only keys outside the reviewed list -- flash messages above all, which
    the page shell renders -- keep the visitor on a full render.
    """

    del request
    return all(
        key in _EVENT_PAGE_UNREAD_SESSION_KEYS
        or key.startswith(_EVENT_PAGE_UNREAD_SESSION_PREFIXES)
        for key in session.keys()
    )


def event_sign_in_dialog(request: HttpRequest, event_id: str) -> HttpResponse:
    """Uncached lazy-loaded sign-in/sign-up dialog body with a fresh CSRF token."""

    from django.shortcuts import render
    from django.urls import reverse

    from accounts.account_entry import signup_is_open
    from accounts.forms import SiteSignupForm
    from accounts.views.login import get_available_providers

    try:
        identity = resolve_public_id(event_id)
    except EventIdentityNotFound as exc:
        raise Http404 from exc
    event_public_path = canonical_detail_path(identity.content_id)
    popup_next = reverse("login_popup_done")
    page_urls = {
        provider["id"]: provider["login_url"]
        for provider in get_available_providers(event_public_path)
    }
    inline_login_providers = [
        {
            "id": provider["id"],
            "name": provider["name"],
            "login_url": provider["login_url"],
            "page_url": page_urls[provider["id"]],
        }
        for provider in get_available_providers(popup_next)
    ]
    dialog_signup_form = SiteSignupForm() if signup_is_open(request) else None
    response = render(
        request,
        "public/_event_sign_in_dialog_body.html",
        {
            "event_public_path": event_public_path,
            "inline_login_providers": inline_login_providers,
            "dialog_signup_form": dialog_signup_form,
        },
    )
    response["Cache-Control"] = "private, no-store, max-age=0"
    return response


def event_registration_count(request: HttpRequest, event_id: str) -> HttpResponse:
    """Fresh registration count for an event, shareable at the edge for <= 60 s."""

    from django.http import JsonResponse

    from events.queries import published_event_registration_count

    if request.method not in {"GET", "HEAD"}:
        return HttpResponse(status=405, headers={"Allow": "GET, HEAD"})
    try:
        identity = resolve_public_id(event_id)
        count = published_event_registration_count(identity)
    except EventIdentityNotFound as exc:
        raise Http404 from exc
    response = JsonResponse({"registration_count": count})
    response["Cache-Control"] = (
        "public, max-age=0, s-maxage=30, stale-while-revalidate=15, stale-if-error=300"
    )
    return response


#: Set (readable by the page's script, never by Django) on a browser whose
#: session remembers an email registration; tells the shared event page to load
#: that browser's own registration card.  Carries no address, id or state.
EVENT_REGISTRATION_MARKER_COOKIE = "dtc_event_reg"


def _mark_email_registration(response: HttpResponse) -> HttpResponse:
    response.set_cookie(
        EVENT_REGISTRATION_MARKER_COOKIE,
        "1",
        max_age=settings.SESSION_COOKIE_AGE,
        secure=settings.SESSION_COOKIE_SECURE,
        httponly=False,
        samesite="Lax",
    )
    return response


def event_registration_card(request: HttpRequest, event_id: str) -> HttpResponse:
    """This browser's own registration card for an event; never cached anywhere.

    The event page is the same for every signed-out visitor, so it can come
    from the shared page cache (intake 7e1c92f6).  A browser that registered by
    email loads its card from here: the pending notice with the address, the
    confirmed notice with the one-click account offer, and the Zoom link (as
    ``data-zoom-join-url``) once the seat is confirmed.  Any other viewer gets
    the card the page already shows.
    """

    from django.shortcuts import render

    if request.method not in {"GET", "HEAD"}:
        return HttpResponse(status=405, headers={"Allow": "GET, HEAD"})
    try:
        identity = resolve_public_id(event_id)
    except EventIdentityNotFound as exc:
        raise Http404 from exc
    event, event_state = _event_page_record(identity)
    context = {
        "event": event,
        "event_state": event_state,
        "registered": request.GET.get("registered", ""),
        **_registration_card_context(request, identity, event, event_state, personal=True),
    }
    if event_state == "upcoming" or context["registered"] == "closed":
        response = render(request, "public/_event_registration_card.html", context)
    else:
        response = HttpResponse(status=204)
    response["Cache-Control"] = "private, no-store, max-age=0"
    if (
        not request.user.is_authenticated
        and EVENT_REGISTRATION_MARKER_COOKIE in request.COOKIES
        and not request.session.get(EVENT_REGISTRATION_SESSION_KEY)
    ):
        # The session that remembered the registration is gone: stop asking.
        response.delete_cookie(EVENT_REGISTRATION_MARKER_COOKIE, samesite="Lax")
    return response


@_public_event_route
def event_detail_without_slug(request: HttpRequest, event_id: str) -> HttpResponse:
    try:
        target = canonical_detail_path(resolve_public_id(event_id).content_id)
    except EventIdentityNotFound as exc:
        merged_path = merged_canonical_path(event_id)
        if merged_path is None:
            raise Http404 from exc
        target = merged_path
    return permanent_public_redirect(request, target=target)


@_public_event_route
def event_detail_slash_alias(request: HttpRequest, event_id: str, slug: str = "") -> HttpResponse:
    """Answer the trailing-slash spelling of an Event detail in one permanent hop.

    Links carrying a CDN-added trailing slash (``/events/<id>/<slug>/`` and ``/events/<id>/``)
    exist in the wild.  The public ID still selects the Event and the slug stays cosmetic, so a
    stale slug plus slash reaches the numeric/current-slug canonical directly, never via a second
    hop.  An ID retired by a reviewed merge answers the same single hop to the event it was
    merged into; any other unknown ID is the bounded event-route 404.
    """

    try:
        target = canonical_detail_path(resolve_public_id(event_id).content_id)
    except EventIdentityNotFound as exc:
        merged_path = merged_canonical_path(event_id)
        if merged_path is None:
            raise Http404 from exc
        target = merged_path
    return permanent_public_redirect(request, target=target)


def _serve_banner_config(
    request: HttpRequest, banner: tuple[str, str, str] | None, *, cache_control: str
) -> HttpResponse:
    from content import media_disk_tier
    from events.pictures import banner_media_record

    if banner is None or not banner[0]:
        response = HttpResponse(status=404)
        response["Cache-Control"] = "max-age=0"
        mark_cookie_independent(response)
        return response
    object_key, content_type, sha256_hex = banner
    content_type = content_type or "image/png"
    record = banner_media_record(
        object_key=object_key, content_type=content_type, sha256_hex=sha256_hex
    )
    try:
        payload = media_disk_tier.read_original(record_checksum(record))
    except MediaStoreError:
        payload = None
    if payload is None:
        store = media_store()
        try:
            payload = read_media_object_cached(store, record)
        except MediaStoreError as error:
            _record_media_failure(request, store=store, record=record, error=error)
            return _media_unavailable()
    response = HttpResponse(payload, content_type=content_type)
    response["Cache-Control"] = cache_control
    mark_cookie_independent(response)
    return response


_BANNER_FIELDS = ("banner_object_key", "banner_content_type", "banner_sha256")


@_public_event_route
def event_banner(request: HttpRequest, event_id: str) -> HttpResponse:
    from event_registrants.models import EventOperatorConfig

    banner = None
    limit = str(MAX_PUBLIC_ID)
    if len(event_id) < len(limit) or (len(event_id) == len(limit) and event_id <= limit):
        # Both sides of the join are indexed. The safe-request router chooses
        # the standby while preserving a recent writer's primary pin.
        banner = (
            EventOperatorConfig.objects.filter(event__public_id=event_id)
            .values_list(*_BANNER_FIELDS)
            .first()
        )
    return _serve_banner_config(request, banner, cache_control=PUBLIC_SHORT_CACHE_CONTROL)


@require_safe
def event_banner_object(request: HttpRequest, scope: str, filename: str) -> HttpResponse:
    """Serve a content-addressed event banner from the configured media store."""

    from event_registrants.models import EventOperatorConfig

    object_key = f"images/events/banners/{scope}/{filename}"
    banner = (
        EventOperatorConfig.objects.filter(banner_object_key=object_key)
        .values_list(*_BANNER_FIELDS)
        .first()
    )
    return _serve_banner_config(request, banner, cache_control=media_variants.VARIANT_CACHE_CONTROL)


@_public_event_route
def podcast_episode_picture(request: HttpRequest, slug: str, route: str) -> HttpResponse:
    """Serve one generated episode picture (``content.podcast_pictures``)."""

    from .models import PodcastEpisodePicture
    from .podcast_pictures import VARIANT_BY_ROUTE

    picture = PodcastEpisodePicture.objects.filter(
        episode_slug=slug, variant=VARIANT_BY_ROUTE[route]
    ).first()
    if picture is None or not picture.image:
        raise Http404
    response = HttpResponse(bytes(picture.image), content_type=picture.content_type or "image/png")
    response["Cache-Control"] = PUBLIC_SHORT_CACHE_CONTROL
    return response


def _newsletter_consent_required() -> bool:
    from accounts.services.newsletter_consent import UNDECIDED_REGISTRATION_CONSENT_REQUIRED

    return UNDECIDED_REGISTRATION_CONSENT_REQUIRED


def event_signup_form(
    event: dict, *, asks_newsletter: bool, newsletter_required: bool, outcome: str = ""
):
    """The event registration fields for ``forms/_signup_form.html``.

    Rendering only: ``event_register`` reads the POST under these exact names
    (``email``, ``display_name``, ``company``, ``newsletter_consent=true``,
    ``sponsor_sharing_consent=true``).  The signed-out card draws every field;
    the signed-in one-click card skips ``email`` and ``display_name``.  The
    ``?registered=`` refusal is shown on its field.
    """

    from django import forms

    fields: dict[str, forms.Field] = {
        "email": forms.EmailField(
            label="Email",
            widget=forms.EmailInput(attrs={"class": "form-control", "autocomplete": "email"}),
        ),
        "display_name": forms.CharField(
            label="Name (optional)",
            required=False,
            widget=forms.TextInput(
                attrs={"class": "form-control", "autocomplete": "name", "id": "id_reg_name"}
            ),
        ),
    }
    if event.get("collect_company"):
        fields["company"] = forms.CharField(
            label="Company",
            required=False,
            widget=forms.TextInput(attrs={"class": "form-control", "autocomplete": "organization"}),
        )
    if asks_newsletter:
        fields["newsletter_consent"] = forms.BooleanField(
            label="I agree to subscribe to the newsletter (you can unsubscribe at any time)",
            required=newsletter_required,
            widget=forms.CheckboxInput(attrs={"class": "form-check-input", "value": "true"}),
        )
    if event.get("sponsor_sharing_enabled"):
        sponsor = event.get("sponsor_name")
        fields["sponsor_sharing_consent"] = forms.BooleanField(
            label="Share my email with the event sponsor" + (f" ({sponsor})" if sponsor else ""),
            required=False,
            widget=forms.CheckboxInput(attrs={"class": "form-check-input", "value": "true"}),
        )
    form_class = type("EventSignupForm", (forms.Form,), dict(fields))
    errors = {
        "invalid_email": ("email", "Please enter a valid email address."),
        "newsletter_required": (
            "newsletter_consent",
            "Please agree to subscribe to the newsletter to register.",
        ),
    }
    form = form_class(auto_id="id_reg_%s")
    if outcome in errors and errors[outcome][0] in fields:
        form = form_class({}, auto_id="id_reg_%s")
        form.errors.clear()
        form.add_error(*errors[outcome])
    return form


def _event_asks_newsletter(viewer) -> bool:
    """Whether the signed-in one-click event form shows the newsletter box."""

    if not getattr(viewer, "is_authenticated", False):
        return True
    from accounts.services.newsletter_consent import registration_asks_newsletter

    return registration_asks_newsletter(viewer)


@csrf_exempt
def event_register(request: HttpRequest, event_id: str, slug: str) -> HttpResponse:
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email
    from django.middleware.csrf import CsrfViewMiddleware
    from django.shortcuts import redirect

    from event_registrants.models import EventOperatorConfig

    if request.method != "POST":
        try:
            return redirect(canonical_detail_path(resolve_public_id(event_id)))
        except EventIdentityNotFound as exc:
            merged_path = merged_canonical_path(event_id)
            if merged_path is None:
                raise Http404 from exc
            return redirect(merged_path)
    if request.user.is_authenticated:
        csrf_failure = CsrfViewMiddleware(lambda _req: HttpResponse()).process_view(
            request, lambda *_args, **_kwargs: HttpResponse(), (), {}
        )
        if csrf_failure is not None:
            return csrf_failure
    try:
        identity = _event_registration.registration_event(
            event_id, request.user.email if request.user.is_authenticated else ""
        )
    except EventIdentityNotFound as exc:
        raise Http404 from exc
    canonical = canonical_detail_path(identity)
    if not accepts_registrations(identity):
        return redirect(f"{canonical}?registered=closed")
    # A referral-gated event (``events.registration_rules``) seats only a
    # signed-in member who meets its rule, judged by the account's own address:
    # the email form, and any address posted with it, never reach a seat.
    from events.registration_rules import may_register, referral_rule

    rule = referral_rule(identity)
    if rule is not None:
        if not (request.user.is_authenticated and request.user.email):
            return redirect(f"{canonical}?registered=sign_in_required")
        if not may_register(request.user, identity, rule=rule):
            return redirect(f"{canonical}?registered=not_eligible")

    # A signed-in visitor registers in one click: the account supplies the
    # address and the name, and the seat is tied to the account.  Everyone else
    # posts the one-off email form.
    #
    # The newsletter question: the email form always asks, and the one-click
    # form asks only an account with no recorded decision
    # (``registration_asks_newsletter``, owner direction 2026-12-06): a member
    # already subscribed, or one who already said no, is not asked and their
    # answer never changes here.  Whether the box must be ticked follows the
    # one switch ``UNDECIDED_REGISTRATION_CONSENT_REQUIRED``.
    from accounts.services.newsletter_consent import (
        UNDECIDED_REGISTRATION_CONSENT_REQUIRED,
        registration_asks_newsletter,
    )

    account = request.user if request.user.is_authenticated and request.user.email else None
    agreed = request.POST.get("newsletter_consent") in {"on", "true", "1", "yes"}
    if account is not None:
        email = account.email.strip()
        display_name = (account.get_full_name() or account.username).strip()[:200]
        asked = registration_asks_newsletter(account)
    else:
        email = str(request.POST.get("email") or "").strip()
        display_name = str(request.POST.get("display_name") or "").strip()[:200]
        asked = True
    normalized_email = email.lower()
    try:
        validate_email(normalized_email)
    except ValidationError:
        return redirect(f"{canonical}?registered=invalid_email")
    if asked and UNDECIDED_REGISTRATION_CONSENT_REQUIRED and not agreed:
        return redirect(f"{canonical}?registered=newsletter_required")
    if account is None:
        from accounts.services.email_verification import has_verified_account_email

        if has_verified_account_email(normalized_email):
            return redirect(f"{canonical}?registered=sign_in_required")
    consent_required = asked and agreed
    company = str(request.POST.get("company") or "").strip()[:200]
    try:
        config: EventOperatorConfig | None = identity.operator_config
    except EventOperatorConfig.DoesNotExist:
        config = None
    sponsor_consent = (
        request.POST.get("sponsor_sharing_consent") in {"on", "true", "1", "yes"}
        if (config is not None and config.sponsor_sharing_enabled)
        else None
    )

    # One click takes the seat (t4430u): a signed-in visitor registers with
    # the account's address at once, a visitor's email form holds a pending
    # seat whose own verification email confirms it.  No questionnaire: the
    # profile step (bio and links) lives on as an onboarding task that points
    # at Account settings, and the Slack join keeps its own extra-info step.
    # The first-touch rule is the course registration's
    # (``courses.services.email_verification``): the address, not the account
    # or the form, decides (``events.registration.register_seat``).
    from events.registration import register_seat

    seat = register_seat(
        identity,
        account=account,
        email=email,
        display_name=display_name,
        newsletter_consent=consent_required,
        company=company,
        sponsor_consent=sponsor_consent,
        defer_confirmed_mail=True,
    )
    registration = seat.registration
    if account is None:
        _remember_email_registration(request, registration)
    if seat.confirmed:
        if account is not None:
            return redirect(f"{canonical}?registered=ok")
    return _mark_email_registration(redirect(canonical))


#: Kept under their old names for the resend view (``events.registration``).
EVENT_VERIFICATION_TTL = _event_registration.EVENT_VERIFICATION_TTL
EVENT_VERIFICATION_MAX_SENDS = _event_registration.EVENT_VERIFICATION_MAX_SENDS
EVENT_REGISTRATION_SESSION_KEY = "event_email_registrations"
_send_event_registration_verification = _event_registration.send_seat_verification


def _remember_email_registration(request: HttpRequest, registration) -> None:
    """Let this browser's event card show the registration's state.

    The card never reads the address or the state from the URL: only the
    browser that submitted the form (or opened the confirmation link) sees it.
    """

    remembered = dict(request.session.get(EVENT_REGISTRATION_SESSION_KEY) or {})
    remembered[str(registration.event_id)] = {
        "registration": str(registration.pk),
        "email": registration.original_email,
    }
    request.session[EVENT_REGISTRATION_SESSION_KEY] = remembered


def _remembered_email_registration(request: HttpRequest, identity):
    from community_base.events.models import EventRegistration

    entry = (request.session.get(EVENT_REGISTRATION_SESSION_KEY) or {}).get(str(identity.pk))
    if not entry:
        return None
    return (
        EventRegistration.objects.filter(pk=entry.get("registration"), event=identity)
        .only("id", "status", "original_email", "event_id")
        .first()
    )


def event_register_resend(request: HttpRequest, event_id: str, slug: str) -> HttpResponse:
    """Send the confirmation email again for this browser's pending registration."""

    from community_base.events.models import EventRegistration
    from django.shortcuts import redirect

    try:
        identity = resolve_public_id(event_id)
    except EventIdentityNotFound as exc:
        raise Http404 from exc
    canonical = canonical_detail_path(identity)
    if request.method != "POST":
        return redirect(canonical)
    remembered = _remembered_email_registration(request, identity)
    if remembered is None and request.user.is_authenticated and request.user.email:
        # A member's pending seat (unconfirmed address), from any browser.
        from django.db.models import Q

        remembered = (
            EventRegistration.objects.filter(
                Q(user=request.user) | Q(normalized_email=request.user.email.strip().lower()),
                event=identity,
                status=EventRegistration.Status.PENDING_VERIFICATION,
            )
            .only("id")
            .first()
        )
    outcome = "resent"
    with transaction.atomic():
        registration = (
            EventRegistration.objects.select_for_update()
            .filter(pk=getattr(remembered, "pk", None))
            .first()
        )
        pending = EventRegistration.Status.PENDING_VERIFICATION
        if registration is None or registration.status != pending:
            return redirect(canonical)
        registration.verification_expires_at = timezone.now() + EVENT_VERIFICATION_TTL
        registration.save(update_fields=["verification_expires_at", "updated_at"])
        if not _send_event_registration_verification(registration, identity, canonical):
            outcome = "resend_limit"
    return redirect(f"{canonical}?registered={outcome}")


def event_registration_verify(request: HttpRequest) -> HttpResponse:
    """The link in the confirmation email: it, and only it, confirms the seat."""

    from community_base.events.models import EventRegistration
    from community_base.events.tokens import RegistrationTokenError, load_registration_token
    from django.shortcuts import redirect

    try:
        payload = load_registration_token(request.GET.get("token", ""), action="verify")
    except RegistrationTokenError as error:
        return _no_store(
            render(
                request,
                "public/event_registration_link.html",
                {"expired": error.code == "expired"},
                status=400,
            )
        )
    from courses.services import email_verification

    with transaction.atomic():
        # Only the seat is locked here: the address is confirmed (and what
        # waits on it cascaded) by the seat's follow-up job, which takes the
        # address lock first, then the seats (``courses.services.email_verification``).
        # One locked read brings everything the confirmation needs: the event
        # (redirect target, mail context), its series (mail sender) and the
        # account (mail recipient, timezone), instead of a lazy round trip to
        # the primary for each.  ``of=("self",)`` locks only the seat row.
        registration = (
            EventRegistration.objects.select_for_update(of=("self",))
            .select_related("event", "event__event_series", "event__operator_config", "user")
            .filter(pk=payload["registration_id"])
            .first()
        )
        if registration is None or registration.version != payload["registration_version"]:
            return _no_store(
                render(
                    request, "public/event_registration_link.html", {"expired": False}, status=400
                )
            )
        # A seat pending since before the event took a referral rule is
        # confirmed only for an account that meets it (``events.registration_rules``).
        from events.registration_rules import may_register

        # A seat pending since before the event closed, or before it took a
        # referral rule, is confirmed only while the event still takes
        # registrations and for an account that meets the rule.
        pending = registration.status == EventRegistration.Status.PENDING_VERIFICATION
        if pending and not accepts_registrations(registration.event):
            return redirect(f"{canonical_detail_path(registration.event)}?registered=closed")
        if pending and not may_register(registration.user, registration.event):
            return redirect(f"{canonical_detail_path(registration.event)}?registered=not_eligible")
        if pending:
            # One durable intent, committed with the seat: the worker confirms
            # the address -- and with it every other first touch waiting on it
            # (intake 223bd9d8) -- then queues the "you're registered" mail and
            # the newsletter consent.  The cascade costs about ten statements,
            # so it runs there, not on this primary-bound click (intake
            # 2a3f03c4), as the course confirm click's job does.
            email_verification.confirm_event_seat(registration)
    _remember_email_registration(request, registration)
    if registration.status == EventRegistration.Status.CONFIRMED:
        _grant_quick_account(request, registration)
    # The event row is already loaded with the seat: no second identity read.
    return _mark_email_registration(redirect(canonical_detail_path(registration.event)))


#: How long after following the confirmation link this browser may create an
#: account for the address in one click.
QUICK_ACCOUNT_TTL = timedelta(minutes=30)
QUICK_ACCOUNT_SESSION_KEY = "event_quick_account"
#: The event whose card offers the login because the address has an account.
QUICK_ACCOUNT_EXISTS_SESSION_KEY = "event_quick_account_exists"
#: The event whose page shows "Your account is ready" after a one-click create.
QUICK_ACCOUNT_READY_SESSION_KEY = "event_quick_account_ready"
#: One-click creates (successful or not) one network address may attempt per hour.
QUICK_ACCOUNT_MAX_ATTEMPTS = 10


def _grant_quick_account(request: HttpRequest, registration) -> None:
    """Following the emailed link proves this browser holds the address.

    That proof, and only that, lets this session create an account for the
    address in one click: the grant names the address, the event and the
    time, expires after ``QUICK_ACCOUNT_TTL`` and is spent by the first try.
    """

    request.session[QUICK_ACCOUNT_SESSION_KEY] = {
        "email": registration.normalized_email,
        "event": str(registration.event_id),
        "registration": str(registration.pk),
        "at": timezone.now().isoformat(),
    }


def _quick_account_grant(request: HttpRequest, identity) -> dict | None:
    from datetime import datetime

    grant = request.session.get(QUICK_ACCOUNT_SESSION_KEY)
    if not isinstance(grant, dict) or grant.get("event") != str(identity.pk):
        return None
    try:
        granted_at = datetime.fromisoformat(str(grant.get("at")))
    except ValueError:
        return None
    if timezone.now() - granted_at > QUICK_ACCOUNT_TTL:
        return None
    return grant


def _account_exists_for_email(email: str) -> bool:
    from allauth.account.models import EmailAddress
    from django.contrib.auth import get_user_model
    from django.db.models import Q

    if EmailAddress.objects.filter(email__iexact=email).exists():
        return True
    return (
        get_user_model()
        .objects.filter(Q(email__iexact=email) | Q(identity__normalized_email=email))
        .exists()
    )


def _quick_account_rate_limited(request: HttpRequest) -> bool:
    from django.core.cache import cache

    key = f"event-quick-account:{request.META.get('REMOTE_ADDR', 'unknown')}"
    cache.add(key, 0, timeout=3600)
    try:
        attempts = cache.incr(key)
    except ValueError:
        attempts = 1
    return attempts > QUICK_ACCOUNT_MAX_ATTEMPTS


def _unique_username(email: str) -> str:
    """``username`` is still a unique column; allauth does not fill it here."""

    from accounts.services.confirmed_accounts import unique_username

    return unique_username(email)


def _create_verified_account(request: HttpRequest, registration):
    """A site account for the address the confirmation link just proved.

    No password: members sign in with Google, GitHub or Slack, and the
    verified address row is what lets a provider's verified address find this
    account (``accounts.auth.ConsolidatingSocialAccountAdapter``).
    """

    from allauth.account.models import EmailAddress
    from community_base.events.models import EventRegistration
    from django.contrib.auth import get_user_model

    email = registration.normalized_email
    name = (registration.display_name or "").strip()
    first_name, _, last_name = name.partition(" ")
    subscribed = bool(registration.newsletter_consent)
    user = get_user_model()(
        email=email,
        username=_unique_username(email),
        first_name=first_name[:150],
        last_name=last_name.strip()[:150],
        newsletter_subscribed=subscribed,
        # The registration's newsletter answer is this person's own decision,
        # so an audience import must not overwrite it.
        newsletter_preference_changed_at=registration.newsletter_consented_at or timezone.now(),
    )
    user.set_unusable_password()
    user.save()
    EmailAddress.objects.create(user=user, email=email, verified=True, primary=True)
    EventRegistration.objects.filter(normalized_email=email, user__isnull=True).update(user=user)
    return user


def event_quick_account(request: HttpRequest, event_id: str, slug: str) -> HttpResponse:
    """Create an account in one click for the address this browser just confirmed.

    The page posts here with ``fetch`` and swaps its registration card and
    masthead in place; without JavaScript the form posts normally and lands
    back on the event page.  Outcomes: ``created`` (signed in), ``exists``
    (an account already holds the address: the visitor logs in with it; it is
    never signed in for them), ``expired`` (no valid grant in this session).
    """

    from community_base.events.models import EventRegistration
    from django.contrib.auth import login
    from django.http import JsonResponse
    from django.shortcuts import redirect

    try:
        identity = resolve_public_id(event_id)
    except EventIdentityNotFound as exc:
        raise Http404 from exc
    canonical = canonical_detail_path(identity)
    if request.method != "POST":
        return redirect(canonical)
    wants_json = "application/json" in request.headers.get("Accept", "")

    def done(outcome: str, status: int = 200) -> HttpResponse:
        if wants_json:
            return _no_store(JsonResponse({"outcome": outcome}, status=status))
        return redirect(canonical if outcome == "created" else f"{canonical}?account={outcome}")

    if request.user.is_authenticated:
        return done("created")
    if _quick_account_rate_limited(request):
        return done("rate_limited", status=429)
    grant = _quick_account_grant(request, identity)
    # Single use: whatever happens next, this grant cannot be tried again.
    request.session.pop(QUICK_ACCOUNT_SESSION_KEY, None)
    if grant is None:
        return done("expired", status=400)
    email = str(grant.get("email") or "")
    with transaction.atomic():
        registration = (
            EventRegistration.objects.select_for_update()
            .filter(
                pk=grant.get("registration"),
                event=identity,
                normalized_email=email,
                status=EventRegistration.Status.CONFIRMED,
            )
            .first()
        )
        if registration is None:
            return done("expired", status=400)
        if _account_exists_for_email(email):
            request.session[QUICK_ACCOUNT_EXISTS_SESSION_KEY] = str(identity.pk)
            return done("exists", status=409)
        user = _create_verified_account(request, registration)
    login(request, user, backend="accounts.backends.DurableAccountBackend")
    request.session[QUICK_ACCOUNT_READY_SESSION_KEY] = str(identity.pk)
    return done("created")


# The two collections behind `public/collection_hub.html`.  Both are dated archives
# that grew past one screen — 55 articles, 98 books — so both page, through the one
# shared paginator (issues #174, #178).  Each entry is the hub's heading, its clean
# canonical base path, its catalogue's accessible label, its description, and the
# query the records come from.
COLLECTION_HUBS = {
    "articles": (
        "Articles",
        "/blog",
        "Article pages",
        (
            "Explore the latest articles on data science, machine learning, and AI from "
            "the DataTalks.Club community. Insights, tutorials, and best practices from "
            "industry experts."
        ),
        catalogue.articles,
    ),
    "books": (
        "Book of the Week",
        "/books",
        "Book archive pages",
        (
            "Discover the latest books in data science, machine learning, and AI. Join our "
            "weekly book discussions with authors at DataTalks.Club and win free copies of "
            "featured books."
        ),
        catalogue.books,
    ),
    "people": (
        "People",
        "/people",
        "People pages",
        (
            "Meet the authors, speakers, podcast guests, and community contributors of "
            "DataTalks.Club."
        ),
        catalogue.people,
    ),
}


@csrf_exempt
def collection_hub(request: HttpRequest, *, collection: str) -> HttpResponse:
    """The blog index and the Book of the Week archive, on the shared paginator.

    The records arrive in their published order — `(published, slug)`
    descending — and that is the order the pages are cut from.  Nothing here sorts,
    filters or renumbers; the collection differs only by which records, which base
    path and which words.
    """

    prefetch_public_stamps()
    heading, base_path, catalogue_label, description, hub_records = COLLECTION_HUBS[collection]
    pagination = paginate_public_request(
        request,
        hub_records(),
        clean_base_path=base_path,
        catalogue_label=catalogue_label,
    )
    if isinstance(pagination, HttpResponse):
        return pagination
    response = _render(
        request,
        "public/collection_hub.html",
        path=pagination.canonical_path,
        title=pagination_title(heading, pagination.page_number),
        description=description,
        context={
            "heading": heading,
            "records": pagination.items,
            "collection": collection,
            "collection_total": pagination.total_items,
            **_pagination_context(pagination),
        },
    )
    # Anonymous catalogue hubs are public but query-bounded (issue #174 keeps the
    # books archive on the same class as `/events/past`).  Keep browser
    # revalidation explicit; ResponsePolicyMiddleware still overrides this for
    # authenticated requests.
    response["Cache-Control"] = "max-age=0, must-revalidate"
    return response


# CSRF middleware runs before method decorators. This read-only callback is exempt so
# unsafe methods reach the explicit 405 response; it performs no mutation.
@csrf_exempt
def podcast_hub(request: HttpRequest, season: str | None = None) -> HttpResponse:
    """The podcast index: the newest season at ``/podcast``, any other at ``/podcast/s<NN>``.

    One season per page, drawn as the /events timeline (``content.podcast_hub``).
    The query string carries nothing; the season lives in the path.
    """

    if request.method not in {"GET", "HEAD"}:
        return _no_store(HttpResponseNotAllowed(("GET", "HEAD")))

    description = (
        # No cadence claim: the episode list has no fixed weekly rhythm.
        "DataTalks.Club podcast hosted by Alexey Grigorev, with data engineers, ML "
        "engineers, and AI practitioners. Listen on Spotify, Apple Podcasts, YouTube."
    )
    platform_links = _hub_platform_links()
    records = catalogue.podcasts()
    if not records:
        # An empty catalogue (a fresh environment before the podcast ingest)
        # still draws the hub, with no season to list, rather than failing.
        if season is not None:
            return _no_store(HttpResponse("Page not found.", status=404))
        response = _render(
            request,
            "public/podcast_hub.html",
            path="/podcast",
            title="DataTalks.Club Podcast — DataTalks.Club",
            description=description,
            context={
                "season": None,
                "episode_total": 0,
                "podcast_platform_links": platform_links,
                "season_links": (),
            },
        )
        response["Cache-Control"] = "max-age=0, must-revalidate"
        return response
    seasons = podcast_seasons(records)
    latest_season = seasons[0].number
    selected_number = latest_season if season is None else int(season)
    season_index = next(
        (index for index, available in enumerate(seasons) if available.number == selected_number),
        None,
    )
    season_path = podcast_season_canonical_path(selected_number)
    if season_index is None or (
        season is not None and request.path_info.rstrip("/") != season_path
    ):
        return _no_store(HttpResponse("Page not found.", status=404))
    if season is not None and request.path_info.endswith("/"):
        return permanent_public_redirect(request, target=season_path)

    newer_season = seasons[season_index - 1] if season_index > 0 else None
    older_season = seasons[season_index + 1] if season_index + 1 < len(seasons) else None
    newer_path = (
        podcast_season_path(newer_season.number, latest=latest_season) if newer_season else ""
    )
    older_path = (
        podcast_season_path(older_season.number, latest=latest_season) if older_season else ""
    )
    title = "DataTalks.Club Podcast"
    if selected_number != latest_season:
        title = f"{title} — Season {selected_number}"
    response = _render(
        request,
        "public/podcast_hub.html",
        # The newest season's own path is the hub itself.
        path=podcast_season_path(selected_number, latest=latest_season),
        title=f"{title} — DataTalks.Club",
        description=description,
        context={
            "season": hub_season(seasons[season_index]),
            "episode_total": sum(len(available.episodes) for available in seasons),
            "podcast_platform_links": platform_links,
            "season_links": tuple(
                {
                    "number": available.number,
                    "path": podcast_season_path(available.number, latest=latest_season),
                }
                for available in seasons
            ),
            "newer_season": newer_season,
            "newer_path": newer_path,
            "older_season": older_season,
            "older_path": older_path,
            "previous_url": _canonical(newer_path) if newer_path else "",
            "next_url": _canonical(older_path) if older_path else "",
        },
    )
    response["Cache-Control"] = "max-age=0, must-revalidate"
    return response


def _hub_platform_links() -> tuple[PlatformLink, ...]:
    """The show's listener destinations in the hub's order (no creator dashboard)."""

    by_provider = {
        link.provider: link for link in podcast_platform_links(catalogue.podcast_platforms())
    }
    return tuple(by_provider[key] for key in HUB_LISTEN_ORDER if key in by_provider)


@require_safe
def article_detail(request: HttpRequest, slug: str) -> HttpResponse:
    prefetch_public_stamps(editorial_only=True)
    article = article_page_record(slug)
    if article is None:
        return _retired_address_redirect(
            request, legacy_redirects.article_target(slug, _article_path)
        )
    # The composed reading view is shared by every viewer (``shared_article_view``).
    composed_article = shared_article_view(article, slug)
    article_trail = trail(("Blog", "/blog"), (article["title"], article["public_path"]))
    if social_subjects.article_uses_in_app_social_card(article):
        og_image = social_subjects.og_image_url(
            "article", slug, social_subjects.article_card_from_record(article)
        )
    else:
        social_image = article["social_image_path"]
        og_image = _canonical(social_image) if social_image else ""
    return _render(
        request,
        "public/article_detail.html",
        path=article["public_path"],
        title=f"{article['title']} — DataTalks.Club",
        description=article["description"],
        context={
            "record": article,
            "breadcrumbs": article_trail,
            # The design system reading page (issue #179) renders this composed value:
            # the byline joined to the people records, the publication date and
            # reading estimate the design writes, and the body as prose sections.
            "article": composed_article,
            "og_type": "article",
            # In-app event-style card unless the article carries a real designed landscape image.
            "og_image_url": og_image,
            "published_time": article["published"],
            "structured_data": _json_ld(
                {
                    "@type": "BlogPosting",
                    "url": _canonical(article["public_path"]),
                    "headline": article["title"],
                    "description": article["description"],
                    "datePublished": article["published"],
                    "author": [
                        {
                            "@type": "Person",
                            "name": author["name"],
                            "url": _canonical(author["public_path"]),
                        }
                        for author in article["author_profiles"]
                    ],
                    **({"image": og_image} if og_image else {}),
                },
                # The FAQPage node, when the article has a FAQ, is written by
                # the FAQ block itself (core/_faq.html) from the questions it
                # draws.
                article_trail,
            ),
        },
    )


#: The strongest wiki topics the episode head names as chips.
HEAD_TOPICS = 4


#: The only reviewed query selector on the podcast pages: ``?t=`` cues the
#: player, which reads it from the address in the browser, so the server
#: renders the same bytes with or without it and a cued request stays
#: shareable (the page cache serves it the canonical entry).  Any other query keeps the response
#: out of every shared store.
_PLAYER_QUERY_KEYS = frozenset({"t"})


def _player_query_is_shareable(request: HttpRequest) -> bool:
    """Whether this episode/transcript request's query may be cached."""

    return request_query_keys(request.META.get("QUERY_STRING", "")) <= _PLAYER_QUERY_KEYS


def _player_context(record: dict, episode_page) -> dict:
    """What `public/_podcast_player.html` reads, for the episode and its transcript page."""

    audio = episode_page.audio
    # The player opens on the audio when its times are the chapters' (or there
    # is no video), else on the video; its length is that source's.
    player_mode = (
        "audio" if audio and (audio.shares_clock or episode_page.video is None) else "video"
    )
    return {
        # Without JavaScript, Play opens the episode on its platform.  A
        # ``?t=`` cue is read by the player script from the address, never
        # here, so every cue shares one rendered (and cached) page.
        "play_href": (
            episode_page.video.watch_url if episode_page.video else episode_page.watch_url
        ),
        "player_mode": player_mode,
        "player_duration": (
            audio.duration_seconds
            if player_mode == "audio" and audio
            else (transcript_minutes(record) or 0) * 60 or None
        ),
        "episode_minutes": transcript_minutes(record),
    }


def _render_podcast_detail(request: HttpRequest, episode: dict) -> HttpResponse:
    # The page's preview image is the episode's in-app social card
    # (``/podcast/<slug>/social``), drawn from this same record.
    og_image_url = social_subjects.og_image_url(
        "podcast", episode["slug"], social_subjects.episode_card_from_record(episode)
    )
    try:
        related_matches = wiki_content.related_episode_matches(episode)
    except ImproperlyConfigured:
        # The same rule as the graph band below: a graph the catalogue cannot
        # supply leaves the page up, and the band falls back to the season.
        related_matches = ()
    podcasts = catalogue.podcasts()
    # Three related episodes, then the way along the catalogue: the episodes
    # either side of this one, in season and episode order.
    related = related_episodes(episode, podcasts, related_matches, limit=3)
    navigation = detail_navigation(podcasts) if isinstance(podcasts, tuple) else None
    if navigation is not None:
        in_order, position_by_slug, latest_season = navigation
        position = position_by_slug.get(episode["slug"])
        if position is None:
            position = next(
                index for index, item in enumerate(in_order) if item["slug"] == episode["slug"]
            )
        previous_episode = in_order[position - 1] if position > 0 else None
        next_episode = in_order[position + 1] if position + 1 < len(in_order) else None
    else:
        fallback_order = sorted(podcasts, key=lambda item: (item["season"], item["episode"]))
        position = next(
            index for index, item in enumerate(fallback_order) if item["slug"] == episode["slug"]
        )
        previous_episode = fallback_order[position - 1] if position > 0 else None
        next_episode = fallback_order[position + 1] if position + 1 < len(fallback_order) else None
        latest_season = max(item["season"] for item in podcasts)
    try:
        episode_graph = wiki_content.episode_graph(episode)
    except ImproperlyConfigured:
        # A graph the published catalogue cannot supply must not take an
        # otherwise useful episode page down or expose graph-contract details.
        # The next import can repair the data while the page keeps its explicit
        # unavailable state.
        episode_graph = wiki_content.unavailable_episode_graph(episode)
    connections = wiki_content.episode_connections(episode_graph, pages=wiki_reader.wiki_pages())
    # Each related episode's tags are the wiki topics it shares with this
    # one, strongest first: the reason it is offered.
    shared_by_slug = {match.slug: match.concepts for match in related_matches}
    related_cards = tuple(
        replace(card, topics=shared_by_slug[record["slug"]][:3])
        if shared_by_slug.get(record["slug"])
        else card
        for record, card in zip(related.records, hub_episodes(related.records), strict=True)
    )
    # The way back is the episode's own season page: "Podcast / Season 25".
    # The season route serves every season, the newest included, so the trail
    # always names a real place to land.
    episode_trail = trail(
        ("Podcast", "/podcast"),
        (f"Season {episode['season']}", podcast_season_canonical_path(episode["season"])),
        (episode["title"], episode["public_path"]),
    )
    episode_entity = {
        "@type": "PodcastEpisode",
        "url": _canonical(episode["public_path"]),
        "name": episode["title"],
        "description": episode["description"],
        "episodeNumber": episode["episode"],
        "partOfSeason": {
            "@type": "PodcastSeason",
            "seasonNumber": episode["season"],
        },
        "partOfSeries": {
            "@type": "PodcastSeries",
            "name": "DataTalks.Club Podcast",
            "url": _canonical("/podcast"),
        },
        **({"datePublished": episode["published"]} if episode["published"] else {}),
        **({"image": og_image_url} if og_image_url else {}),
    }
    episode_page = detail_episode(
        episode,
    )
    topic_further = wiki_content.episode_topic_further(
        connections.topics, pages=wiki_reader.wiki_pages()
    )
    response = _render(
        request,
        "public/podcast_detail.html",
        path=episode["public_path"],
        title=f"{episode['title']} — DataTalks.Club Podcast",
        description=episode["description"],
        context={
            "record": episode,
            "episode": episode_page,
            "guest_cards": guest_cards(
                episode_page.guests,
                records=podcasts,
                current_slug=episode["slug"],
                speaker_titles=speaker_titles_by_short(guest.key for guest in episode_page.guests),
            ),
            "previous_episode": previous_episode,
            "next_episode": next_episode,
            **_player_context(episode, episode_page),
            "related": related,
            "episode_date": episode_date(episode),
            "episode_minutes": transcript_minutes(episode),
            "related_cards": related_cards,
            "connections": connections,
            # The show notes, with each topic's first mention linked to the
            # wiki; and the strongest topics as the head's chips.
            "summary_runs": link_topics(
                episode_page.summary_paragraphs or (episode_page.description,),
                connections.topics,
            ),
            "head_topics": connections.topics[:HEAD_TOPICS],
            "more_topics": max(0, len(connections.topics) - HEAD_TOPICS),
            # What the episode links to itself, then the books and events its
            # strongest wiki topics point to.
            "topic_reading": topic_reading(
                [card.url for card in connections.reading]
                + [item.url for item in topic_further if item.url]
                + _topic_guides(connections.topics),
                event_titles=(
                    item.label for item in topic_further if item.kind == "event" and not item.url
                ),
            ),
            "season_path": podcast_season_path(episode["season"], latest=latest_season),
            "episode_graph": episode_graph,
            "og_type": "article",
            "og_image_url": og_image_url,
            "published_time": episode["published"] or "",
            "structured_data": _json_ld(
                episode_entity,
                episode_trail,
            ),
            "breadcrumbs": episode_trail,
        },
    )
    response["Cache-Control"] = (
        "max-age=0" if _player_query_is_shareable(request) else "no-store, max-age=0"
    )
    return response


def _podcast_by_number(season: str, episode: str) -> dict:
    """The one episode numbered ``season``/``episode``, or 404."""

    matches = [
        record
        for record in catalogue.podcasts()
        if record["season"] == int(season) and record["episode"] == int(episode)
    ]
    if len(matches) != 1:
        raise Http404
    return matches[0]


@csrf_exempt
def podcast_detail(request: HttpRequest, season: str, episode: str, slug: str) -> HttpResponse:
    """Resolve an episode by season and episode number; the title slug is cosmetic.

    Any spelling other than the canonical ``/podcast/s18/e09-<slug>`` -- another
    slug, unpadded numbers -- is a permanent redirect to it, query kept.
    """

    if request.method not in {"GET", "HEAD"}:
        return _no_store(HttpResponseNotAllowed(("GET", "HEAD")))
    record = _podcast_by_number(season, episode)
    if request.path_info != record["public_path"]:
        return permanent_public_redirect(request, target=record["public_path"])
    if (
        "transcript" not in record
        and record.get("has_transcript")
        and "transcript_chapters" not in record
    ):
        record = catalogue.podcast(str(record["slug"])) or record
    return _render_podcast_detail(request, record)


@csrf_exempt
def podcast_transcript(
    request: HttpRequest, season: str, episode: str, slug: str | None = None
) -> HttpResponse:
    """The episode's transcript as its own page, with the episode's player.

    It answers at the episode's canonical path plus ``/transcript``; any other
    spelling (another slug, ``/podcast/s18/e09/transcript``) redirects there.
    """

    if request.method not in {"GET", "HEAD"}:
        return _no_store(HttpResponseNotAllowed(("GET", "HEAD")))
    # The transcript page needs only numbering + canonical path to redirect:
    # route records are the lightweight metadata projection (no people
    # derivation), unlike _podcast_by_number's full podcasts() list which the
    # episode detail page needs for related/navigation.  On cold misses this
    # skips the people-index read and per-episode derivation.
    # Both halves come from one stamp (catalogue.podcast_transcript_bundle)
    # so the precomputed chapters/minutes/max describe the full blob.
    try:
        season_number, episode_number = int(season), int(episode)
    except (TypeError, ValueError) as error:
        raise Http404 from error
    # Canonical redirect first, without the full transcript blob: the probe
    # is the lightweight metadata projection only (no people derivation, no
    # transcript JSONB).  A wrong-slug hit redirects with no blob DB read.
    probe = next(
        (
            candidate
            for candidate in catalogue.podcast_route_records()
            if candidate.get("season") == season_number
            and candidate.get("episode") == episode_number
        ),
        None,
    )
    if probe is None:
        raise Http404
    probe_path = f"{probe['public_path']}/transcript"
    if request.path_info != probe_path:
        return permanent_public_redirect(request, target=probe_path)
    # Same-stamp route + blob for the render, so the precomputed
    # chapters/minutes/max describe this exact transcript.
    route_record, record = catalogue.podcast_transcript_bundle(season_number, episode_number)
    if route_record is None or record is None:
        raise Http404
    page_path = f"{route_record['public_path']}/transcript"
    if request.path_info != page_path:
        return permanent_public_redirect(request, target=page_path)
    # Reuse the metadata's precomputed minutes/max for the player and audio
    # clock: same values the transcript scans would compute (the bundle is
    # one stamp, so they describe this blob), with no O(transcript) passes.
    # Copied onto the full record only for this request's composition; the
    # transcript template never reads these keys directly.
    for _key in ("transcript_minutes", "transcript_max_seconds"):
        _value = route_record.get(_key)
        if isinstance(_value, int) and not isinstance(_value, bool):
            record[_key] = _value
        elif isinstance(_value, float):
            record[_key] = _value
    # Load the full blob without people-derived credits: the transcript
    # template never reads guests/resources, so catalogue.podcast()'s people
    # read is pure overhead on this path.  Same published filter, canonical
    # path and stamp invalidation, so redirects and cache behaviour match.
    episode_page = transcript_episode(
        record,
        transcript_chapters=route_record.get("transcript_chapters"),
    )
    if not episode_page.transcript:
        raise Http404
    # "Podcast / Season 25 / <episode>": the trail stops at the episode, the
    # page this one belongs to.
    page_trail = trail(
        ("Podcast", "/podcast"),
        (f"Season {record['season']}", podcast_season_canonical_path(record["season"])),
        (record["title"], record["public_path"]),
        ("Transcript", page_path),
    )
    response = _render(
        request,
        "public/podcast_transcript.html",
        path=page_path,
        title=f"Transcript: {record['title']} — DataTalks.Club Podcast",
        description=f"The full transcript of {record['title']}, the DataTalks.Club podcast.",
        context={
            "record": record,
            "episode": episode_page,
            **_player_context(record, episode_page),
            "og_type": "article",
            "structured_data": _json_ld(
                {
                    "@type": "WebPage",
                    "url": _canonical(page_path),
                    "name": f"Transcript: {record['title']}",
                    "isPartOf": {
                        "@type": "PodcastEpisode",
                        "url": _canonical(record["public_path"]),
                    },
                },
                page_trail,
            ),
            "breadcrumbs": page_trail,
        },
    )
    response["Cache-Control"] = (
        "max-age=0" if _player_query_is_shareable(request) else "no-store, max-age=0"
    )
    return response


@csrf_exempt
def podcast_transcript_text(
    request: HttpRequest,
    season: str,
    episode: str,
    slug: str,
) -> HttpResponse:
    """The episode transcript as a UTF-8 plain-text download, from the catalogue."""

    if request.method not in {"GET", "HEAD"}:
        return _no_store(HttpResponseNotAllowed(("GET", "HEAD")))
    record = _podcast_by_number(season, episode)
    download_path = f"{record['public_path']}/transcript.txt"
    if request.path_info != download_path:
        return permanent_public_redirect(request, target=download_path)
    if "transcript" not in record and record.get("has_transcript"):
        record = catalogue.podcast(str(record["slug"])) or record
    view = episode_view(record)
    if not view.transcript:
        raise Http404
    filename = "dtc-podcast-" + record["public_path"].removeprefix("/podcast/").replace("/", "-")
    response = HttpResponse(transcript_text(view), content_type="text/plain; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}.txt"'
    response["Cache-Control"] = "max-age=0, must-revalidate"
    return response


@csrf_exempt
def podcast_episode_short_redirect(request: HttpRequest, season: str, episode: str) -> HttpResponse:
    """Redirect the short ``/podcast/s18/e09`` (or ``.../e09/``) to the canonical."""

    if request.method not in {"GET", "HEAD"}:
        return _no_store(HttpResponseNotAllowed(("GET", "HEAD")))
    record = _podcast_by_number(season, episode)
    return permanent_public_redirect(request, target=record["public_path"])


_FUSED_LEGACY_EPISODE_PATTERN = re.compile(
    r"s(?P<season>[0-9]{2,4})e(?P<episode>[0-9]{2,4})-(?P<tail>.+)\Z", re.ASCII
)
_BARE_FUSED_LEGACY_EPISODE_PATTERN = re.compile(
    r"s(?P<season>[0-9]{2,4})e(?P<episode>[0-9]{2,4})\Z", re.ASCII
)


def _podcasts_numbered(season: int, episode: int) -> list[dict]:
    """Every episode numbered ``season``/``episode`` (normally exactly one)."""

    return [
        record
        for record in catalogue.podcast_route_records()
        if record["season"] == season and record["episode"] == episode
    ]


def _podcast_legacy_target(slug: str) -> str | None:
    """Resolve a retired flat/fused podcast slug to its canonical episode path.

    The old static site served every episode at ``/podcast/<slug>.html`` (and
    the late-era fused ``/podcast/sNNeNN-<slug>.html``); the source map is the
    episode's own record -- the season/episode numbers when the slug carries
    them, otherwise an exact source-slug hit, the import boundary's
    ``.md``-stripped slug, or the canonical public tail.  A slug with no
    episode behind it is a real 404, never a generic redirect.
    """

    if not slug:
        return None
    fused = _FUSED_LEGACY_EPISODE_PATTERN.fullmatch(slug)
    bare = _BARE_FUSED_LEGACY_EPISODE_PATTERN.fullmatch(slug)
    if fused is not None:
        numbered = _podcasts_numbered(int(fused["season"]), int(fused["episode"]))
        if len(numbered) == 1:
            return str(numbered[0]["public_path"])
        slug = fused["tail"]
    elif bare is not None:
        numbered = _podcasts_numbered(int(bare["season"]), int(bare["episode"]))
        if len(numbered) == 1:
            return str(numbered[0]["public_path"])
        return None
    target = catalogue.podcast_path_for_slug(slug)
    if target is not None:
        return target
    unextended = slug.removesuffix(".md")
    if unextended != slug:
        target = catalogue.podcast_path_for_slug(unextended)
        if target is not None:
            return target
    candidates = catalogue.podcast_route_records()
    for candidate in candidates:
        public_tail = str(candidate["public_path"]).rsplit("/", 1)[-1].split("-", 1)[-1]
        if public_tail == slug or public_tail == unextended:
            return str(candidate["public_path"])
    alias = legacy_redirects.PODCAST_ALIASES.get(unextended)
    if alias is not None:
        return alias
    return legacy_redirects.podcast_title_target(
        unextended, (str(candidate["public_path"]) for candidate in candidates)
    )


@csrf_exempt
def podcast_legacy_redirect(request: HttpRequest, slug: str, fused: str = "") -> HttpResponse:
    """Redirect a retired flat/fused podcast address to the episode, or 404."""

    if request.method not in {"GET", "HEAD"}:
        return _no_store(HttpResponseNotAllowed(("GET", "HEAD")))
    lookup = f"{fused}-{slug}" if fused else slug
    target = _podcast_legacy_target(lookup)
    if target is None:
        raise Http404
    return permanent_public_redirect(request, target=target)


@csrf_exempt
def book_dated_redirect(request: HttpRequest, source_slug: str) -> HttpResponse:
    """Redirect a book's dated address (``/books/<YYYYMMDD-slug>.html``, bare or with a
    trailing slash) permanently to its dateless canonical.

    The mapping is the catalogue's own: the dated spelling is the book's source slug,
    and the target is the public path the book's synced record publishes.  A row
    synced before the dateless path existed still names the dated path as its
    canonical; that page renders rather than redirecting to itself.
    """

    if request.method not in {"GET", "HEAD"}:
        return _no_store(HttpResponseNotAllowed(("GET", "HEAD")))
    book = catalogue.book(source_slug)
    if book is None:
        return _retired_address_redirect(
            request, legacy_redirects.book_target(source_slug, _book_path_at)
        )
    if request.path_info != book["public_path"]:
        return permanent_public_redirect(request, target=book["public_path"])
    return _render_book_detail(request, book)


@require_safe
def book_detail(request: HttpRequest, slug: str) -> HttpResponse:
    prefetch_public_stamps()
    public_path = f"/books/{slug}.html"
    composition = book_page_composition_at(public_path)
    if composition is None:
        return _retired_address_redirect(request, legacy_redirects.book_target(slug, _book_path_at))
    book = composition.book_meta or catalogue.book_at(public_path)
    if book is None:
        return _retired_address_redirect(request, legacy_redirects.book_target(slug, _book_path_at))
    return _render_book_detail(request, book, composition=composition)


def _render_book_detail(
    request: HttpRequest,
    book: dict,
    *,
    composition: Any = None,
) -> HttpResponse:
    # The book's own summary is source Markdown, not plain text — it used to be
    # printed literally (asterisks and all).  It goes through the same
    # Markdown-then-shared-sanitizer path an article body uses
    # (content.article_content.render_body_markdown), so a source list becomes a
    # real `<ul>` and `**bold**` becomes `<strong>` without trusting the source.
    # The summary markup, the attributed threads and their rendered paragraphs
    # are deterministic in the synced state, so they come from the one shared
    # per-state composition instead of being recomputed per request.
    if composition is None:
        composition = book_page_composition(book)
    book_trail = trail(("Books", "/books"), (book["title"], book["public_path"]))
    return _render(
        request,
        "public/book_detail.html",
        path=book["public_path"],
        title=book.get("seo_title") or f"{book['title']} — DataTalks.Club Books",
        description=book["description"],
        context={
            "record": book,
            "breadcrumbs": book_trail,
            "summary_html": composition.summary_html,
            "summary_is_block": composition.summary_is_block,
            "threads": composition.threads,
            "threads_html": composition.threads_html,
            "question_count": composition.question_count,
            "og_type": "book",
            "og_image_url": _canonical(book["image_path"]) if book["image_path"] else "",
            "structured_data": _json_ld(
                {
                    "@type": "Book",
                    "url": _canonical(book["public_path"]),
                    "name": book["title"],
                    "description": book["description"] or book["summary"],
                    # The book's own byline: names, and the profile address for an
                    # author this site publishes one for.  It used to emit the
                    # record's raw author keys as if they were names.
                    "author": [
                        {
                            "@type": "Person",
                            "name": author["name"],
                            **(
                                {"url": _canonical(author["public_path"])}
                                if author["public_path"]
                                else {}
                            ),
                        }
                        for author in book["author_profiles"]
                    ],
                    **({"image": _canonical(book["image_path"])} if book["image_path"] else {}),
                },
                book_trail,
            ),
        },
    )


def _truncate_meta_description(text: str, max_length: int = 160) -> str:
    cleaned = " ".join(text.split()).strip()
    if len(cleaned) <= max_length:
        return cleaned
    clipped = cleaned[: max_length - 1]
    if " " in clipped:
        clipped = clipped.rsplit(" ", 1)[0]
    return clipped.rstrip(" ,;:-") + "…"


@require_safe
def person_social_image(request: HttpRequest, slug: str) -> HttpResponse:
    """Serve the designed 1200 x 630 social card for one public profile."""

    payload = shared_person_social_card(slug, _person_portrait_bytes)
    if payload is None:
        raise Http404
    response = HttpResponse(payload, content_type="image/png")
    response["Cache-Control"] = PUBLIC_SHORT_CACHE_CONTROL
    return response


def _person_portrait_bytes(person: dict[str, Any]) -> bytes | None:
    """The profile photo bytes when the media store can provide them."""

    path = person.get("image_path") or ""
    if not path:
        return None
    record = catalogue.media_at(path)
    if record is None:
        return None
    try:
        return read_media_object(media_store(), record)
    except MediaStoreError:
        return None


@require_safe
def person_detail(request: HttpRequest, slug: str) -> HttpResponse:
    from content.person_content import shared_person_view

    # Warm in this worker (composed profile + site chrome held locally): skip
    # the stamp batch so a page-cache miss is lookup + store (``<=2`` total)
    # instead of lookup + stamps + shared + store.
    if not _person_warm_locally(slug):
        prefetch_public_stamps()

    found = shared_person_view(slug)
    if found is None:
        return _retired_address_redirect(
            request, legacy_redirects.person_target(slug, _person_path)
        )
    person, profile = found
    person_trail = trail(("People", "/people"), (person["title"], person["public_path"]))
    if person.get("seo_title"):
        seo_title = person["seo_title"]
    elif profile.is_podcast_guest:
        seo_title = f"{person['title']} — Podcast Guest — DataTalks.Club"
    else:
        seo_title = f"{person['title']} — DataTalks.Club"
    raw_description = (
        person["summary"]
        or (profile.guest_intro.summary if profile.guest_intro else "")
        or f"{person['title']} — DataTalks.Club"
    )
    response = _render(
        request,
        "public/person_detail.html",
        path=person["public_path"],
        title=seo_title,
        description=_truncate_meta_description(raw_description),
        context={
            "record": person,
            "person": profile,
            "og_type": "profile",
            "og_image_url": request.build_absolute_uri(social_public_path(person["slug"])),
            "structured_data": _json_ld(
                {
                    "@type": "Person",
                    "url": _canonical(person["public_path"]),
                    "name": person["title"],
                    **(
                        alexey_person_fields()
                        if person["public_path"] == ALEXEY_PATH
                        else {"sameAs": [link["url"] for link in person["links"]]}
                    ),
                    **({"image": _canonical(person["image_path"])} if person["image_path"] else {}),
                },
                person_trail,
            ),
            "breadcrumbs": person_trail,
        },
    )
    if not any(item.state_label for group in profile.groups for item in group.items):
        # Only past events: no count on this page can still move.
        from core.page_cache import COUNT_FREE_RESPONSE_ATTR

        setattr(response, COUNT_FREE_RESPONSE_ATTR, True)
    return response


@csrf_exempt
def wiki_hub(request: HttpRequest) -> HttpResponse:
    """The Wiki landing page: search first, then the ways into a topic.

    The hub has no query state.  A search term sent here (an old `/wiki?q=`
    link) goes to the results page, and any other query, such as the retired
    catalogue's `?page=`, goes to the clean hub, since every topic is on it.
    """

    if request.method not in {"GET", "HEAD"}:
        return _no_store(HttpResponseNotAllowed(("GET", "HEAD")))
    prefetch_public_stamps()
    query = request.GET.get("q", "").strip()[:200]
    if query:
        response = HttpResponseRedirect(f"/wiki/search?{urlencode({'q': query})}")
        response["Cache-Control"] = "private, no-store, max-age=0"
        return response
    if request.GET:
        return HttpResponsePermanentRedirect("/wiki")
    stats = wiki_hub_content.stats()
    return _render(
        request,
        "public/wiki_hub.html",
        path="/wiki",
        title="Wiki — DataTalks.Club",
        description=(
            "Notes on data and AI topics, written from DataTalks.Club podcast episodes, "
            "events and books, with links to the sources."
        ),
        context={
            "stats": stats,
            "wiki_graph": home_wiki_graph(),
            "featured_roadmaps": wiki_hub_content.featured_roadmaps(),
            "featured_topics": wiki_hub_content.featured_topics(),
            "areas": wiki_hub_content.areas(),
            "kind_rows": wiki_hub_content.kind_rows(),
            "start_goals": wiki_hub_content.start_goals(),
            "letter_groups": wiki_hub_content.letter_groups(),
        },
    )


#: How many related topics a wiki page names as chips under its summary.
WIKI_TOPIC_CHIPS = 8
#: How many episodes a wiki page lists before the rest fold behind "Show all".
WIKI_EPISODES_FOLD = 10


def _topic_guides(topics: tuple[Any, ...], *, strongest: int = 3, limit: int = 3) -> list[str]:
    """The articles that link the episode's strongest wiki topics, each once."""

    guides: dict[str, None] = {}
    for topic in topics[:strongest]:
        for path in articles_citing(topic.url):
            guides.setdefault(path)
    return list(guides)[:limit]


@require_safe
def wiki_detail(request: HttpRequest, slug: str) -> HttpResponse:
    prefetch_public_stamps()
    # The page's own "Related Pages" list gives way to the designed block drawn
    # from its curated ``related:`` list, so the body ends where that section
    # starts; anything after it (a later section) still renders.  Every derived
    # fragment below is deterministic in the synced state, so it comes from the
    # one shared per-state entry instead of being recomputed per request.
    fragments = wiki_content.wiki_detail_fragments_by_slug(
        slug,
        topic_chips=WIKI_TOPIC_CHIPS,
        episodes_fold=WIKI_EPISODES_FOLD,
    )
    if fragments is None:
        raise Http404
    page = fragments.page_meta
    wiki_trail = trail(("Wiki", "/wiki"), (page["title"], page["public_path"]))
    last_updated = page.get("last_updated")
    article_data = {
        "@type": "Article",
        "url": _canonical(page["public_path"]),
        "headline": page["title"],
        "description": page["summary"],
    }
    if last_updated:
        article_data["dateModified"] = last_updated
    return _render(
        request,
        "public/wiki_detail.html",
        path=page["public_path"],
        title=f"{page['title']} — DataTalks.Club Wiki",
        description=page["summary"],
        context={
            "record": page,
            "last_updated": date.fromisoformat(last_updated) if last_updated else None,
            "body_html": fragments.body_html,
            "sources_html": fragments.sources_html,
            "related_html": fragments.related_html,
            "episodes_html": fragments.episodes_html,
            "reading_html": fragments.reading_html,
            "closing_html": fragments.closing_html,
            "wiki_sources": fragments.wiki_sources,
            "related_cards": fragments.related_cards,
            "topic_chips": fragments.topic_chips,
            "episodes_fold": WIKI_EPISODES_FOLD,
            "breadcrumbs": wiki_trail,
            "og_type": "article",
            "structured_data": _json_ld(article_data, wiki_trail),
        },
    )


_WIKI_FIXED_SLASH_TARGETS = {
    "graph": "/wiki/graph",
    "special-pages": "/wiki/special-pages",
}


@csrf_exempt
def wiki_slash_alias(request: HttpRequest, slug: str) -> HttpResponse:
    """Redirect the trailing-slash spelling of a rendered Wiki page in one hop.

    Only a page the Wiki actually renders is a target: a published editorial slug, the graph,
    the special-pages index, or one of its known categories.  Exactly one trailing slash is
    removed; nothing else about the path is guessed, so any other spelling stays a 404.
    """

    if request.method not in {"GET", "HEAD"}:
        return _no_store(HttpResponseNotAllowed(("GET", "HEAD")))
    target = _WIKI_FIXED_SLASH_TARGETS.get(slug)
    if target is None and slug.startswith("special-pages/"):
        category = slug.removeprefix("special-pages/")
        if category in WIKI_SPECIAL_CATEGORIES:
            target = f"/wiki/special-pages/{category}"
    if target is None:
        page = wiki_reader.wiki_page(slug)
        if page is None:
            raise Http404
        target = page["public_path"]
    return permanent_public_redirect(request, target=target)


@csrf_exempt
def wiki_search(request: HttpRequest) -> HttpResponse:
    """`/wiki/search?q=` is the ranked results page; bare `/wiki/search` is a topic.

    The podwiki publishes an editorial page about search at this slug, and its
    graph links topic nodes to `/wiki/search?q=<term>`, so the term is the
    switch: without `q` the topic page renders, a blank term goes back to the
    hub, and a term renders every matching topic, best first.  The live
    dropdown on the hub reads the same ranking from `wiki_search_live`.
    """

    if request.method not in {"GET", "HEAD"}:
        return _no_store(HttpResponseNotAllowed(("GET", "HEAD")))
    if "q" not in request.GET:
        return wiki_detail(request, "search")
    query = " ".join(request.GET.get("q", "").split())[:200]
    if not query:
        return _no_store(HttpResponseRedirect("/wiki"))
    response = _render(
        request,
        "public/wiki_search.html",
        path="/wiki/search",
        title=f"{query} — Search — DataTalks.Club Wiki",
        description="Wiki topics matching your search.",
        context={
            "query": query,
            "results": wiki_hub_content.search(query),
            "stats": wiki_hub_content.stats(),
        },
    )
    # Search results are the spec's explicitly private surface.  The route
    # registry vetoes sharing a `q` request too; this keeps the contract true
    # at the view even if that entry ever moves.
    response["Cache-Control"] = "private, no-store, max-age=0"
    return response


@require_safe
def wiki_search_live(request: HttpRequest) -> JsonResponse:
    """The hub's live search: the top ranked topics for `q`, as JSON."""

    query = " ".join(request.GET.get("q", "").split())[:200]
    results = wiki_hub_content.search(query) if query else ()
    response = JsonResponse(
        {
            "query": query,
            "total": len(results),
            "results": [topic.as_json() for topic in results[: wiki_hub_content.LIVE_RESULTS]],
            "all_url": f"/wiki/search?{urlencode({'q': query})}" if query else "",
        }
    )
    response["Cache-Control"] = "private, no-store, max-age=0"
    return response


@require_safe
def wiki_graph(request: HttpRequest) -> HttpResponse:
    return _render(
        request,
        "public/wiki_graph.html",
        path="/wiki/graph",
        title="Wiki — DataTalks.Club",
        description=(
            "Explore wiki topics, typed content pages, people, podcasts, and books across the "
            "DataTalks.Club podcast archive."
        ),
        context={
            "graph_groups": wiki_content.graph_groups(),
            "graph_totals": wiki_content.graph_totals(),
            "neighbourhood": wiki_content.busiest_neighbourhood(),
        },
    )


@require_safe
def wiki_graph_json(request: HttpRequest) -> JsonResponse:
    return JsonResponse(catalogue.wiki_graph())


@require_safe
def wiki_search_json(request: HttpRequest) -> JsonResponse:
    return JsonResponse(catalogue.wiki_search())


@require_safe
def wiki_special(request: HttpRequest, category: str = "all") -> HttpResponse:
    pages = wiki_reader.wiki_pages()
    special_tags = set(WIKI_SPECIAL_CATEGORIES.values())
    if category == "all":
        pages = tuple(page for page in pages if special_tags.intersection(page["tags"]))
    else:
        tag = WIKI_SPECIAL_CATEGORIES.get(category)
        if tag is None:
            raise Http404
        pages = tuple(page for page in pages if tag in page["tags"])
    return _render(
        request,
        "public/wiki_special.html",
        path="/wiki/special-pages" if category == "all" else f"/wiki/special-pages/{category}",
        title="Special pages — DataTalks.Club Wiki",
        description=(
            "Browse the guides, comparisons, roadmaps, transitions, and how-tos in the wiki."
        ),
        context={
            "records": pages,
            "category": category,
            "categories": WIKI_SPECIAL_CATEGORIES,
        },
    )


def _xml_response(body: str) -> HttpResponse:
    return HttpResponse(body, content_type="application/xml; charset=utf-8")


@require_safe
def wiki_feed(request: HttpRequest) -> HttpResponse:
    items = "".join(
        "<item><title>{}</title><link>{}</link><description>{}</description></item>".format(
            xml_escape(page["title"]),
            xml_escape(_canonical(page["public_path"])),
            xml_escape(page["summary"]),
        )
        for page in wiki_reader.wiki_pages()[-30:]
    )
    return _xml_response(
        '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
        "<title>DataTalks.Club Wiki</title><link>https://datatalks.club/wiki</link>"
        f"{items}</channel></rss>"
    )


@require_safe
def wiki_sitemap(request: HttpRequest) -> HttpResponse:
    return section_sitemap(request, section="wiki")


@require_safe
def wiki_robots(request: HttpRequest) -> HttpResponse:
    body = "User-agent: *\nDisallow: /\n" if settings.NOINDEX else "User-agent: *\nAllow: /wiki/\n"
    return HttpResponse(body, content_type="text/plain; charset=utf-8")


@require_safe
def wiki_asset(request: HttpRequest, asset: str) -> FileResponse:
    public_path = f"/wiki/assets/{asset}"
    if public_path not in catalogue.wiki_asset_paths():
        raise Http404
    path = WIKI_ASSET_ROOT / asset
    if not path.is_file() or path.is_symlink():
        raise Http404
    return FileResponse(path.open("rb"), content_type="image/png")


#: An original may be replaced under the same URL (a re-synced file gets a new
#: checksum but keeps its path), so it is not immutable: browsers and the edge
#: keep it an hour, then revalidate with ``If-None-Match``, which the view
#: answers with a ``304`` from the record alone -- no object-store read.  The
#: stale windows let CloudFront serve the old copy while that runs.
PUBLIC_MEDIA_CACHE_CONTROL = (
    "public, max-age=3600, s-maxage=3600, stale-while-revalidate=86400, stale-if-error=86400"
)


def _media_etag(checksum: str, suffix: str = "") -> str:
    """A strong ETag from the record's stored sha256 (intake ba090043)."""

    return f'"{checksum}{suffix}"'


def _etag_matches(request: HttpRequest, etag: str) -> bool:
    """Whether ``If-None-Match`` names ``etag`` (weak comparison, RFC 9110 13.1.2)."""

    header = request.META.get("HTTP_IF_NONE_MATCH", "")
    if not header:
        return False
    tags = parse_etags(header)
    return "*" in tags or any(tag.removeprefix("W/") == etag for tag in tags)


def _image_response(
    response: HttpResponseBase, *, etag: str, cache_control: str
) -> HttpResponseBase:
    response["ETag"] = etag
    response["Cache-Control"] = cache_control
    return mark_cookie_independent(response)


@require_safe
def media(request: HttpRequest, media_path: str) -> HttpResponseBase:
    """Serve one recorded public image through the configured media store.

    The public URL, the response status, and the response header shape are unchanged
    from the era when the bytes lived in the git working tree.  An unrecognised path is
    still an ordinary ``404``; a *recorded* object that cannot be retrieved and verified
    fails closed as an uncacheable ``502`` so an edge cache can never memorise an origin
    outage as "not found".

    The ETag is the record's checksum, so a conditional request that still holds
    those bytes gets a ``304`` without any object-store read, and verified bytes are
    reused from ``read_media_object_cached`` instead of being fetched and re-hashed
    on every request.
    """

    public_path = f"/images/{media_path}"
    record = catalogue.media_at(public_path)
    if record is None:
        raise Http404
    # A disk-tier hit (and a conditional request for it) is answered from the
    # record's stored checksum alone.  ``media_store()`` resolves its configuration from
    # the runtime-settings registry, which costs 1-15 SQL statements on a cold
    # or expired read, so it is only built when the bytes must come from the
    # store (intake fb007a68: originals showed db_n 1/15 after the tier shipped).
    # The tier file is re-hashed against the record's checksum, so a hit is
    # exactly the bytes the store would verify and serve.
    from content import media_disk_tier

    payload: bytes | None = None
    try:
        checksum = record_checksum(record)
    except MediaStoreError:
        checksum = ""
    if checksum:
        payload = media_disk_tier.read_original(checksum)
    if payload is not None:
        etag = _media_etag(checksum)
        if _etag_matches(request, etag):
            return _image_response(
                HttpResponseNotModified(), etag=etag, cache_control=PUBLIC_MEDIA_CACHE_CONTROL
            )
    else:
        store = media_store()
        try:
            etag = _media_etag(store.expected_checksum(record))
            if _etag_matches(request, etag):
                return _image_response(
                    HttpResponseNotModified(), etag=etag, cache_control=PUBLIC_MEDIA_CACHE_CONTROL
                )
            payload = read_media_object_cached(store, record)
        except MediaStoreError as error:
            _record_media_failure(request, store=store, record=record, error=error)
            return _media_unavailable()
    response = FileResponse(
        BytesIO(payload),
        content_type=record["content_type"],
        filename=record_filename(record),
    )
    return _image_response(response, etag=etag, cache_control=PUBLIC_MEDIA_CACHE_CONTROL)


@require_safe
def media_variant(
    request: HttpRequest, width: int, digest: str, media_path: str
) -> HttpResponseBase:
    """Serve a smaller WebP copy of one recorded raster image (content/media_variants.py).

    Unknown widths, non-raster records and widths at or above the original's are
    an ordinary ``404``.  A digest that no longer names the published original
    redirects (uncached) to the current variant; an unreadable original fails
    closed exactly like the original's own route.  A conditional request whose
    ``If-None-Match`` names the variant gets a ``304`` before any cache or store read.
    """

    public_path = f"/images/{media_path}"
    if width not in media_variants.VARIANT_WIDTHS:
        raise Http404
    record = media_variants.variant_record(public_path)
    if record is None:
        raise Http404
    if not media_variants.is_current(record, digest):
        redirect = HttpResponseRedirect(media_variants.variant_url(public_path, record, width))
        redirect["Cache-Control"] = "no-store"
        return redirect
    try:
        etag = _media_etag(record_checksum(record), f"-w{width}")
        if _etag_matches(request, etag):
            return _image_response(
                HttpResponseNotModified(),
                etag=etag,
                cache_control=media_variants.VARIANT_CACHE_CONTROL,
            )
        payload = media_variants.render_variant(record, width)
    except media_variants.VariantTooWide:
        raise Http404 from None
    except MediaStoreError as error:
        _record_media_failure(request, store=media_store(), record=record, error=error)
        return _media_unavailable()
    return _image_response(
        HttpResponse(payload, content_type="image/webp"),
        etag=etag,
        cache_control=media_variants.VARIANT_CACHE_CONTROL,
    )


def _media_unavailable() -> HttpResponse:
    """Return the fail-closed media response: no bytes, no detail, no caching."""

    response = HttpResponse(
        "Image temporarily unavailable.\n",
        status=502,
        content_type="text/plain; charset=utf-8",
    )
    response["Cache-Control"] = "no-store"
    return response


def _record_media_failure(
    request: HttpRequest,
    *,
    store: MediaStore,
    record: dict[str, Any],
    error: MediaStoreError,
) -> None:
    """Emit exactly one redacted structured event for a failed media read."""

    try:
        key = record_key(record)
    except MediaStoreError:
        key = ""
    record_event(
        "public_media_object_unavailable",
        request=request,
        properties={
            "media_store_backend": store.name,
            "media_failure_reason": error.reason,
            # The record key is a public URL fragment, but it is still reduced to a
            # digest so no filename, bucket, or key ever reaches the log stream.
            "media_record_digest": hashlib.sha256(key.encode("utf-8")).hexdigest()[:16],
        },
    )


def _downloads_entries() -> tuple[tuple[str, str], ...]:
    """/resources and each resource page, while the catalogue is released."""

    if not getattr(settings, "DOWNLOADS_CATALOG_ENABLED", False):
        return ()
    return (
        ("/resources", ""),
        *((f"/resources/{record['slug']}", "") for record in catalogue.download_worksheets()),
    )


def _section_records(section: str) -> tuple[tuple[str, str], ...]:
    # /slack is a database-owned page: it is listed when a row publishes it and
    # absent when none does, rather than being a permanent entry that 404s.
    # Read lazily: only the main section lists it, and every other section
    # must not pay a synced-table read (nor the content family) for it.
    if section == "main":
        slack_entries = ((SLACK_PUBLIC_PATH, ""),) if catalogue.slack_page() is not None else ()
        consulting = catalogue.consulting_page()
        consulting_entries = (
            ((consulting["public_path"], consulting["last_updated"]),) if consulting else ()
        )
        # The tool finder is database-owned the same way: listed while its row exists.
        finder_entries = (
            (("/tools/agent-evaluation-tool-finder", ""),)
            if catalogue.agent_eval_tool_finder() is not None
            else ()
        )
        return (
            ("/", ""),
            ("/newsletter", ""),
            ("/tools/mlops-maturity-scan", ""),
            ("/tools/parquet-viewer", ""),
            # The legal pages (/terms, /privacy, /impressum) carry noindex, so they stay out.
            *slack_entries,
            *consulting_entries,
            *finder_entries,
            *_downloads_entries(),
        )
    if section == "docs":
        # The docs read model is the single source of the published tree, so the
        # sitemap enumerates every synced page instead of a hand-picked sample
        # that drifts as pages are added, renamed or retired.
        seen_paths: set[str] = set()
        docs_records: list[tuple[str, str]] = []
        for page in docs_pages():
            public_path = str(page["public_path"]).rstrip("/")
            if public_path in seen_paths:
                continue
            seen_paths.add(public_path)
            docs_records.append((public_path, ""))
        return tuple(docs_records)
    if section == "faq":
        entries = [("/faq", "")]
        for faq in faq_courses():
            entries.append((faq["public_path"], ""))
            entries.extend((part["path"], "") for part in faq["sections"])
        return tuple(entries)
    if section == "blog":
        return (("/blog", ""),) + tuple(
            (record["public_path"], record["published"][:10]) for record in catalogue.articles()
        )
    if section == "podcast":
        # An episode with a transcript also publishes the transcript page: its
        # own indexable URL with a self canonical (intake a76a3764).
        podcast_entries: list[tuple[str, str]] = [("/podcast", "")]
        for record in catalogue.podcasts():
            podcast_entries.append((record["public_path"], record["published"][:10]))
            if record.get("has_transcript"):
                podcast_entries.append((f"{str(record['public_path']).rstrip('/')}/transcript", ""))
        return tuple(podcast_entries)
    if section == "books":
        return (("/books", ""),) + tuple(
            (record["public_path"], record["published"][:10]) for record in catalogue.books()
        )
    if section == "people":
        return (("/people", ""),) + tuple(
            (record["public_path"], "") for record in catalogue.people()
        )
    if section == "events":
        event_entries = tuple(
            (record["public_path"], record["starts_at"][:10])
            for record in published_event_records()
            if not (record.get("series") and record["series"].get("is_hidden"))
        )
        series_entries = public_event_series_for_sitemap()
        return (("/events", ""), ("/events/past", "")) + series_entries + event_entries
    if section == "courses":
        family_slugs = (
            Cohort.objects.filter(visible=True, course__visible=True)
            .order_by("course__slug")
            .values_list("course__slug", flat=True)
            .distinct()
        )
        # A family with a shared current curriculum is as fresh as its last
        # curriculum import; its family, module and lesson entries carry
        # that date as lastmod (what the IndexNow ping diffs on).
        curriculum_lastmod = {
            slug: updated_at.date().isoformat()
            for slug, updated_at in SharedCurriculum.objects.filter(
                course__visible=True
            ).values_list("course__slug", "updated_at")
            if updated_at is not None
        }
        entries = [("/courses", "")]
        entries.extend(
            (f"/courses/{slug}", curriculum_lastmod.get(slug, "")) for slug in family_slugs
        )
        # The one learner-project gallery, when any course has passed public
        # work to show. Filtered or paginated states stay out.
        has_gallery = ProjectSubmission.objects.filter(
            passed=True,
            volunteer_review_only=False,
            project__course__visible=True,
            project__course__course__visible=True,
        ).exists()
        if has_gallery:
            entries.append(("/courses/projects", ""))
        # Families with a shared current curriculum also publish their
        # cohort-free module and lesson paths.  Query-context URLs, cohort
        # landings, homework/operations, and GitHub archives stay out.
        shared_modules = (
            SharedModule.objects.filter(
                published=True,
                curriculum__course__visible=True,
            )
            .order_by("curriculum__course__slug", "position", "id")
            .values_list("curriculum__course__slug", "slug")
        )
        entries.extend(
            (f"/courses/{course}/{module}", curriculum_lastmod.get(course, ""))
            for course, module in shared_modules
        )
        shared_lessons = (
            SharedLesson.objects.filter(
                published=True,
                module__published=True,
                module__curriculum__course__visible=True,
            )
            .order_by("module__curriculum__course__slug", "module__slug", "position", "id")
            .values_list("module__curriculum__course__slug", "module__slug", "slug")
        )
        entries.extend(
            (f"/courses/{course}/{module}/{lesson}", curriculum_lastmod.get(course, ""))
            for course, module, lesson in shared_lessons
        )
        # Every shared course also publishes each module's cohort-free
        # homework page (the homework as course content), dated by its
        # curriculum's last import (a rollover to the next cohort's homework
        # is such an import).
        homework_modules = (
            CohortSharedModule.objects.filter(
                terminal_homework__isnull=False,
                cohort__visible=True,
                shared_module__published=True,
                shared_module__retired_at__isnull=True,
                shared_module__curriculum__course__visible=True,
            )
            .order_by("shared_module__curriculum__course__slug", "shared_module__position", "id")
            .values_list(
                "shared_module__curriculum__course__slug",
                "shared_module__slug",
                "shared_module__curriculum__updated_at",
            )
        )
        seen_homework: set[str] = set()
        for course, module, updated_at in homework_modules:
            path = f"/courses/{course}/{module}/homework"
            if path in seen_homework:
                continue
            seen_homework.add(path)
            entries.append((path, updated_at.date().isoformat() if updated_at else ""))
        return tuple(entries)
    if section == "wiki":
        discovery = (
            ("/wiki", ""),
            ("/wiki/graph", ""),
            ("/wiki/special-pages", ""),
            *((f"/wiki/special-pages/{category}", "") for category in WIKI_SPECIAL_CATEGORIES),
        )
        return discovery + tuple((record["public_path"], "") for record in wiki_reader.wiki_pages())
    raise Http404


def _w3c_datetime(value: Any) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


#: Section -> path prefix of the synced rows that render its pages.
_SITEMAP_ROW_PREFIXES = {
    "blog": "/blog/",
    "podcast": "/podcast/",
    "books": "/books/",
    "people": "/people/",
    "faq": "/faq",
}


def _content_lastmods(section: str) -> dict[str, str]:
    """When each page of ``section`` last changed, by public path.

    The sync writers save a row only when its checksum moved
    (``content.sync_parsers.base``), so a row's ``updated_at`` is when the
    content it renders last changed -- not when the sync last ran.  Events are
    database-owned rows with the same column; their date used to be the event
    date, in the future for upcoming events (intake a76a3764).  Sections whose
    pages have no content timestamp (the course catalogue, the static main
    pages) return nothing.
    """

    from community_base.knowledge_base.models import KnowledgeBasePage

    from content.models import SyncedDocument

    stamps: dict[str, Any] = {}
    if section in _SITEMAP_ROW_PREFIXES:
        rows = SyncedDocument.objects.filter(
            source__is_enabled=True,
            is_published=True,
            public_path__startswith=_SITEMAP_ROW_PREFIXES[section],
        ).values_list("public_path", "updated_at")
        for path, updated_at in rows:
            if path and updated_at and (path not in stamps or updated_at > stamps[path]):
                stamps[path] = updated_at
        if section == "podcast":
            for path, updated_at in list(stamps.items()):
                stamps.setdefault(f"{path.rstrip('/')}/transcript", updated_at)
    elif section in {"wiki", "docs"}:
        prefix = "/wiki/" if section == "wiki" else "/docs/"
        for path, updated_at in KnowledgeBasePage.objects.filter(
            public_path__startswith=prefix
        ).values_list("public_path", "updated_at"):
            if path and updated_at:
                stamps[path.rstrip("/") if section == "docs" else path] = updated_at
    elif section == "events":
        from community_base.events.models import Event, EventSeries

        by_public_id = dict(Event.objects.values_list("public_id", "updated_at"))
        for record in published_event_records():
            event_updated_at = by_public_id.get(record.get("public_id"))
            if not event_updated_at:
                continue
            stamps[str(record["public_path"])] = event_updated_at
            # A series page lists its events: it changed when one of them did
            # (or the series row itself), never at its next occurrence's date.
            series = record.get("series") or {}
            series_path = str(series.get("path") or "")
            if series_path:
                stamps[series_path] = max(
                    stamps.get(series_path, event_updated_at), event_updated_at
                )
        for slug, series_updated_at in EventSeries.objects.values_list("slug", "updated_at"):
            series_path = f"/events/series/{slug}"
            if series_path in stamps and series_updated_at > stamps[series_path]:
                stamps[series_path] = series_updated_at
    return {path: _w3c_datetime(value) for path, value in stamps.items()}


def _sitemap_entries(section: str) -> list[tuple[str, str]]:
    """The section's URLs with the real last change of each one's content.

    A page with a content timestamp carries it; a hub or list page carries
    the newest change among the pages below it; anything else keeps what
    ``_section_records`` gave it.
    """

    records = _section_records(section)
    lastmods = _content_lastmods(section)
    entries: list[tuple[str, str]] = []
    for path, fallback in records:
        lastmod = lastmods.get(path, "")
        if not lastmod and lastmods:
            prefix = path.rstrip("/") + "/"
            lastmod = max(
                (value for key, value in lastmods.items() if key.startswith(prefix)),
                default="",
            )
        entries.append((path, lastmod or fallback))
    return entries


@require_safe
def section_sitemap(request: HttpRequest, section: str) -> HttpResponse:
    del request
    urls = []
    for path, lastmod in _sitemap_entries(section):
        lastmod_xml = f"<lastmod>{xml_escape(lastmod)}</lastmod>" if lastmod else ""
        urls.append(f"<url><loc>{xml_escape(_canonical(path))}</loc>{lastmod_xml}</url>")
    return _xml_response(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{''.join(urls)}</urlset>"
    )


def production_sitemap() -> str:
    sitemaps = "".join(
        f"<sitemap><loc>{xml_escape(location)}</loc></sitemap>"
        for location in EXPECTED_SITEMAP_LOCATIONS
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{sitemaps}</sitemapindex>"
    )
