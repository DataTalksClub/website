"""The DataTalks.Club Academy pages, calendars and sitemap.

Every response reads the synced Academy rows (``content.catalogue``).  A
database without them -- an empty one, or a content repository that has no
``academy/`` -- answers 404 everywhere: there is no file, build or upstream to
fall back to.

The public program PDF of each program (``overview.pdf`` and
``overview-de.pdf`` beside its page) is drawn here from the program's synced
overview text plus its facts, outcomes, weeks, project, prerequisites and
teacher; the full syllabus is sent by email only and is no route.

The pages render through the site's own shell (``core/content_page.html``)
under the site's own content security policy: their forms post to this site's
JSON endpoints (``academy.api``).  Confirmation links carry a token in the
query, so the confirmation page (and the other ``noindex`` page, the QR
materials page) is never shared or stored; every indexable page is an ordinary
public editorial page.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from functools import lru_cache
from xml.sax.saxutils import escape

from django.http import Http404, HttpRequest, HttpResponse, HttpResponsePermanentRedirect
from django.http.response import HttpResponseRedirect
from django.shortcuts import render
from django.views.decorators.http import require_safe

from content import catalogue
from content.public_views import permanent_public_redirect
from core.cache_policy import PUBLIC_SHORT_CACHE_CONTROL
from core.middleware import mark_cookie_independent
from core.ttl_cache import TieredTTLCache

from . import documents, presentation, supplied
from .calendars import calendar_for

ACADEMY_ROOT = presentation.ACADEMY_ROOT

#: Layouts the Academy draws with the site's shared templates rather than one of
#: its own: an article reads like a blog post, and the article index lists like
#: the blog index.  Every other layout is ``academy/<layout>.html``.
SHARED_TEMPLATES = {
    "article": "public/article_detail.html",
    "articles": "public/collection_hub.html",
}


def _private(response: HttpResponse) -> HttpResponse:
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _shared_or_404() -> dict:
    shared = catalogue.academy_shared()
    if not shared:
        raise Http404
    return shared["data"]


@require_safe
def page(request: HttpRequest, path: str = "") -> HttpResponse:
    pages = catalogue.academy_pages()
    record = catalogue.academy_page(f"{ACADEMY_ROOT}{path}", pages)
    if record is None:
        raise Http404
    if record["layout"] == "program" and (updates := record["data"].get("planned_updates")):
        query = request.GET.urlencode()
        return _private(HttpResponseRedirect(f"{updates}?{query}" if query else updates))
    shared = _shared_or_404()
    try:
        context = presentation.page_context(record, shared, pages)
    except LookupError as error:
        raise Http404 from error
    layout = record["layout"]
    response = render(request, SHARED_TEMPLATES.get(layout, f"academy/{layout}.html"), context)
    if record.get("noindex"):
        # The confirmation page and the QR materials page: never indexed and
        # never shared.  The confirmation link carries its token in the query.
        return _private(response)
    # Every other page is an indexable editorial page: the route registry
    # classifies it as public, so the apex serves it without the noindex
    # header and with the short shared cache every editorial page has.
    response["X-Content-Type-Options"] = "nosniff"
    return response


def page_slash_redirect(request: HttpRequest, path: str) -> HttpResponse:
    """Answer the slashless spelling of a published page with one 301 to its canonical.

    Every Academy page lives at a slashed address (``/academy/guides/<slug>/``);
    the slashless spelling redirects there in one hop, the way ``/faq`` and
    ``/docs`` do, only when that page is published -- any other path is a real
    404 and no target is ever inferred.
    """

    target = f"{ACADEMY_ROOT}{path}/"
    if catalogue.academy_page(target) is None:
        raise Http404
    return permanent_public_redirect(request, target=target)


def session_slides_redirect(request: HttpRequest, path: str) -> HttpResponse:
    """Answer a session page's ``slides/`` address with one 301 to its deck.

    Answer engines cite ``/academy/sessions/<slug>/slides/`` (and the slashless
    or ``slides.pdf`` spellings) for a session that published its slides.  The
    hop goes to the deck PDF the page itself links (``data.slides``), or to the
    session page when it has no deck.  A path that names no published page is
    a real 404.
    """

    record = catalogue.academy_page(f"{ACADEMY_ROOT}{path}")
    if record is None:
        raise Http404
    slides = (record.get("data") or {}).get("slides")
    target = f"/{slides.lstrip('/')}" if slides else record["public_path"]
    return permanent_public_redirect(request, target=target)


#: The overview PDFs drawn since the last sync, by (program, file).  The
#: drawing is pure, so a file is rebuilt only when its program's row changes.
#: The entry is kept in this worker (LRU) and in the shared cache, so a repeat
#: anonymous hit on any worker serves the stored bytes with no database, disk,
#: S3 or render work; a synced-document write replaces the shared generation
#: at once and on commit, so the next hit rebuilds.  A miss (unknown program,
#: non-program layout, empty academy) raises before anything is stored, so only
#: the published files occupy the cache.
@dataclass(frozen=True)
class _OverviewEntry:
    body: bytes
    etag: str
    checksum: str
    public_path: str


#: How long one built file serves every worker (at once when saved through
#: Django: model writes clear both tiers).
OVERVIEW_CACHE_TTL_SECONDS = 600.0
_OVERVIEW_CACHE_LABELS = frozenset({"content.synceddocument", "cb_content_sync.contentsource"})
_overview_cache: TieredTTLCache[tuple[str, str], _OverviewEntry] = TieredTTLCache(
    "academy-overview-pdf",
    ttl_seconds=OVERVIEW_CACHE_TTL_SECONDS,
    shared_ttl_seconds=OVERVIEW_CACHE_TTL_SECONDS,
    invalidated_by_labels=_OVERVIEW_CACHE_LABELS,
)
#: Retired process-local file store (kept for import compatibility).
OVERVIEW_CACHE_SIZE = 16


def _clear_overview_cache() -> None:
    """Drop the overview PDFs from this worker and the shared cache (tests)."""

    _overview_cache.clear()
    _overview_cache._shared.clear()  # noqa: SLF001 - the tiers share one lifetime


def _build_overview_entry(name: str, filename: str, lang: str) -> _OverviewEntry:
    """Draw one overview file; raises ``Http404`` when no program publishes it."""

    record = catalogue.academy_page(f"{ACADEMY_ROOT}{name}/")
    if record is None or record.get("layout") != "program":
        raise Http404
    shared = _shared_or_404()
    body = supplied.pdf(name, supplied.OVERVIEW, lang) or documents.overview(record, shared, lang)
    return _OverviewEntry(
        body=body,
        etag=_etag(body),
        checksum=str(record.get("checksum") or ""),
        public_path=str(record.get("public_path") or f"{ACADEMY_ROOT}{name}/"),
    )


def _etag(body: bytes) -> str:
    return '"' + hashlib.sha256(body).hexdigest()[:32] + '"'


@require_safe
def overview_pdf(request: HttpRequest, name: str, filename: str) -> HttpResponse:
    """The public program PDF of a program: facts, schedule, curriculum and
    instructor, drawn from the program's synced overview text and data.

    ``/academy/<program>/overview.pdf`` is the English file and
    ``overview-de.pdf`` the German one.  Any other file under a program is no
    route at all: the syllabus by email has no public address.
    """

    lang = presentation.OVERVIEW_LANGS.get(filename)
    if lang is None:
        raise Http404
    entry = _overview_cache.get_or_compute(
        (name, filename), lambda: _build_overview_entry(name, filename, lang)
    )
    body = entry.body
    response = HttpResponse(body, content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="{name}-{filename}"'
    response["Cache-Control"] = PUBLIC_SHORT_CACHE_CONTROL
    response["ETag"] = entry.etag
    response["X-Content-Type-Options"] = "nosniff"
    # A PDF has no <head>, so its canonical address travels in a Link header.
    response["Link"] = f'<{presentation.absolute(entry.public_path)}{filename}>; rel="canonical"'
    if request.META.get("HTTP_IF_NONE_MATCH") == response["ETag"]:
        # Not modified: the body is dropped with the status.
        response.status_code = 304
        response.content = b""
        response["Content-Length"] = 0
        del response["Content-Disposition"]
    mark_cookie_independent(response)
    return response


@require_safe
def calendar(request: HttpRequest, name: str) -> HttpResponse:
    sessions_page = presentation.sessions_page_of(catalogue.academy_pages())
    if sessions_page is None:
        raise Http404
    data = sessions_page["data"]
    if name == data["series"]["calendar_slug"]:
        selected = data["sessions"]
    else:
        selected = [session for session in data["sessions"] if session["id"] == name]
    if not selected:
        raise Http404
    links = {
        number: presentation.absolute(path)
        for number, path in presentation.session_event_paths(
            data["series"]["calendar_slug"]
        ).items()
    }
    body = calendar_for(
        data, selected, fallback=presentation.absolute(sessions_page["public_path"]), links=links
    )
    response = HttpResponse(body, content_type="text/calendar; charset=utf-8")
    return _private(response)


@require_safe
def sitemap(request: HttpRequest) -> HttpResponse:
    body = _sitemap_xml(catalogue.synced_stamp(catalogue.EDITORIAL_SOURCE_SLUG))
    if body is None:
        raise Http404
    response = HttpResponse(body, content_type="application/xml; charset=utf-8")
    response["X-Content-Type-Options"] = "nosniff"
    return response


@lru_cache(maxsize=4)
def _sitemap_xml(stamp: tuple[int, str]) -> str | None:
    """The sitemap's XML for one sync of the Academy rows; ``None`` when empty.

    Keyed by the editorial source's ``synced_stamp`` (the source that publishes
    ``academy_page``): the pages and their ``updated_at`` change only with a
    sync, and a sync moves the stamp, so the body is built -- and the
    ``SyncedDocument`` lastmod scan runs -- once per sync per process instead
    of on every page-cache miss.
    """

    pages = [
        record
        for record in catalogue.academy_pages()
        if isinstance(record.get("sitemap"), int) and not record.get("noindex")
    ]
    if not pages:
        return None
    pages.sort(key=lambda record: (record["sitemap"], record["public_path"]))
    locations = [presentation.absolute(record["public_path"]) for record in pages]
    # The public program PDFs are indexed with their programs; the syllabus by
    # email is not listed, because it has no address.
    locations += presentation.overview_pdf_urls(pages)
    lastmods = _page_lastmods()
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(
            f"  <url><loc>{escape(location)}</loc>{_lastmod_xml(location, lastmods)}</url>"
            for location in locations
        )
        + "\n</urlset>\n"
    )


def _page_lastmods() -> dict[str, str]:
    """When each Academy page's synced row last changed, by absolute URL.

    The sync writes a row only when its checksum moved, so ``updated_at`` is the
    page's last content change (intake a76a3764).
    """

    from datetime import UTC

    from content.models import SyncedDocument

    rows = SyncedDocument.objects.filter(
        content_kind=catalogue.ACADEMY_PAGE_KIND, is_published=True, source__is_enabled=True
    ).values_list("public_path", "updated_at")
    return {
        presentation.absolute(path): updated_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        for path, updated_at in rows
        if path and updated_at
    }


def _lastmod_xml(location: str, lastmods: dict[str, str]) -> str:
    """A page's lastmod; an overview PDF takes its programme page's."""

    lastmod = lastmods.get(location) or lastmods.get(location.rsplit("/", 1)[0] + "/", "")
    return f"<lastmod>{lastmod}</lastmod>" if lastmod else ""


@require_safe
def layoff_proof(request: HttpRequest) -> HttpResponse:
    """The series' first address; old links keep working and keep their campaign."""

    target = presentation.sessions_page_of(catalogue.academy_pages())
    if target is None:
        raise Http404
    query = request.META.get("QUERY_STRING", "")
    location = target["public_path"] + (f"?{query}" if query else "")
    return _private(HttpResponsePermanentRedirect(location))


#: The images the retired Astro build served under /academy/, at the address
#: the media parser now publishes them.  Social caches hold the Open Graph cards
#: and the session slides printed the QR codes, so exactly these files -- and no
#: other path -- move permanently.
LEGACY_IMAGES = frozenset(
    {
        "og/home.png",
        "og/agentic-engineering.png",
        "og/ai-engineering.png",
        "og/sessions.png",
        *(f"qr/session-{number}.{suffix}" for number in (1, 2, 3) for suffix in ("png", "svg")),
    }
)


@require_safe
def legacy_image(request: HttpRequest, name: str) -> HttpResponse:
    if name not in LEGACY_IMAGES:
        raise Http404
    return HttpResponsePermanentRedirect(f"/images/academy/{name}")
