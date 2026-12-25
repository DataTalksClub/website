"""Host-scoped indexing and shared-cache policy for the public apex."""

import time

from django.conf import settings
from django.core.exceptions import DisallowedHost
from django.http import (
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseNotAllowed,
    HttpResponsePermanentRedirect,
)
from django.middleware.clickjacking import XFrameOptionsMiddleware
from django.middleware.security import SecurityMiddleware
from django.urls import Resolver404, resolve
from django.utils.cache import (
    get_conditional_response,
    patch_cache_control,
    patch_vary_headers,
    set_response_etag,
)
from django.utils.http import http_date

from core.cache_policy import (
    EDITORIAL_DETAIL,
    PUBLIC_CACHE_VARY_FIELDS,
    PUBLIC_CATALOG_DETAIL,
    PUBLIC_HUB_FEED,
    ROUTE_CACHE_CLASSES,
    SHAREABLE_CACHE_CLASSES,
    STABLE_RELEASE_ASSET,
    cache_control_directives,
    cache_vary_fields,
)
from core.middleware import (
    _is_credential_bearing_request,
    _is_private_surface,
    _resolved_view_path,
    apply_private_no_store,
    apply_security_headers,
    has_sensitive_query_key,
    response_may_stay_shareable,
)
from core.page_cache import (
    COUNT_FREE_VIEWS,
    PAGE_TRANSITION_AT_ATTR,
    QUIET_RESPONSE_ATTR,
    STORED_AT_ATTR,
)
from core.robots import COHORT_ROBOTS_VALUE, keeps_noindex

_PUBLIC_HTML_CLASSES = frozenset({EDITORIAL_DETAIL, PUBLIC_HUB_FEED, PUBLIC_CATALOG_DETAIL})
# Per-class edge TTLs (spec 02):
# - EDITORIAL_DETAIL (3600 s): articles, podcasts, books, wiki, docs, FAQ,
#   academy pages/PDFs, resources, and course family pages change only on
#   content sync or editorial edits (both invalidate CloudFront via
#   deploy/edge_refresh.py); 1 hour keeps distant edge POPs warm without
#   Origin Shield round-trips while keeping browser max-age=0 so purges take
#   effect on the next fetch.
# - PUBLIC_HUB_FEED (300 s): home, hubs, feeds, and event pages update more
#   often when events are published or edited; 5 min cuts origin hits 5x while
#   keeping newly published events visible quickly.
# - PUBLIC_CATALOG_DETAIL (300 s): course list, cohort overview, shared modules
#   and lessons, and galleries change infrequently for anonymous readers
#   (logged-in learners bypass the edge).
_EDGE_TTL_BY_CLASS: dict[str, int] = {
    EDITORIAL_DETAIL: 3600,
    PUBLIC_HUB_FEED: 300,
    PUBLIC_CATALOG_DETAIL: 300,
}
_STALE_WHILE_REVALIDATE_SECONDS = 300
# Quiet public pages (intakes 62054647, a76a3764): a page requested less often
# than every s-maxage per edge location used to miss the edge on every visit,
# and the long tail of the sitemap (books, people, wiki, past events) is exactly
# that: a crawler meets each URL a few times a day.  For pages without live
# registration state the edge keeps its copy for up to a day in total while
# it refetches the page in the background once s-maxage has passed, so a quiet
# page is still an edge hit and the next reader after that refetch gets the
# refreshed copy: a change is visible within minutes of the next visit.
# s-maxage + this window stays within the CloudFront cache policy's max TTL
# (86400 s, aws-infra main/edge-live/website-cache.tf); deploys and content
# syncs that change a page refresh its edge family (.github/workflows/edge-refresh.yml,
# deploy/edge_refresh.py: every family below is under one of its
# HTML_DOCUMENT_PATHS; never /* or hashed assets, intake 29d35506).
_EDGE_RETENTION_SECONDS = 86400
# Views whose anonymous bytes hold no live registration state or other
# time-critical content: the page cache's count-free views plus the reviewed
# editorial, people and course catalogue pages below.  A past event page is
# quiet too, but the view decides that per response (``QUIET_RESPONSE_ATTR``):
# an upcoming event's page carries its registration card.  Home, upcoming
# events and every unreviewed view keep the short window.  Logged-in learners
# never reach the edge copy.
_QUIET_EDGE_VIEWS = frozenset(
    # Count-free views that reach the edge at all: a private one (the signed-in
    # leaderboard) has no shared copy to retain.
    view
    for view in COUNT_FREE_VIEWS
    if ROUTE_CACHE_CLASSES.get(view, "") in SHAREABLE_CACHE_CLASSES
) | {
    "academy.views.page",
    "content.legal_views.impressum",
    "content.legal_views.privacy",
    "content.legal_views.terms",
    # A person page lists the talks a person gave; an upcoming talk appears
    # there, but without a registration count or form, and a stale copy only
    # lasts until the next visit after s-maxage.
    "content.public_views.person_detail",
    "core.views.newsletter",
    "courses.views.course.course_family_view",
    "courses.views.course.course_view",
    "courses.views.course_list.course_list",
}
# Clean permanent redirects (``/people.html`` -> ``/people``) are code-owned
# and never change between deploys; they share the quiet-page window.
_REDIRECT_EDGE_TTL_SECONDS = 600
_EDGE_REDIRECT_STATUSES = frozenset({301, 308})
_STALE_IF_ERROR_SECONDS = 86400
_IMAGE_EDGE_TTL_SECONDS = 86400
_IMAGE_STALE_WHILE_REVALIDATE_SECONDS = 604800


#: Response types that get the public page edge lifetime and ETag/304: HTML
#: pages and the Atom feed, which is the same document for every reader and
#: is served from the page cache (intake 3d5da444).
_EDGE_PAGE_CONTENT_TYPES = frozenset({"text/html", "application/atom+xml"})


def _resolver_match(request):
    match = getattr(request, "resolver_match", None)
    if match is None:
        # An anonymous page-cache hit returns before Django resolves the URL,
        # so resolve it here; otherwise cached public pages stay noindex.
        try:
            match = resolve(request.path_info)
        except Resolver404:
            match = None
    return match


def _matched_view(request):
    override = getattr(request, "cache_view_override", None)
    if override:
        return override
    return _resolved_view_path(_resolver_match(request))


def _lift_noindex(request, response):
    """Drop the site-wide ``noindex`` from an eligible public page.

    A cohort page keeps ``noindex, follow`` whatever its cache class: robots
    and caching are separate decisions (``core.robots``, intake 2e866577).
    """

    if keeps_noindex(request, response, _resolver_match(request)):
        response["X-Robots-Tag"] = COHORT_ROBOTS_VALUE
    elif response.has_header("X-Robots-Tag"):
        del response["X-Robots-Tag"]


def _public_success(request, response, view=None):
    if view is None:
        view = _matched_view(request)
    return (
        request.method in {"GET", "HEAD"}
        and response.status_code == 200
        and not response.cookies
        and not response.has_header("Set-Cookie")
        and not request.META.get("CSRF_COOKIE_USED")
        and not cache_control_directives(response.get("Cache-Control", "")).intersection(
            {"private", "no-store"}
        )
        and not has_sensitive_query_key(request)
        and not request.META.get("HTTP_AUTHORIZATION")
        and not getattr(getattr(request, "user", None), "is_authenticated", False)
        and view is not None
        and ROUTE_CACHE_CLASSES.get(view, "") in SHAREABLE_CACHE_CLASSES
        and response_may_stay_shareable(request, response)
    )


def _csrf_cookie_only_public_page(request, response, view):
    """An anonymous, query-free public HTML page whose only cookie is the CSRF token.

    A registration form on the page makes Django set ``csrftoken``, so the response stays
    ``no-store`` and out of every shared cache; it is still the one public page for every
    reader, so it must stay indexable.
    """

    if view is None or request.META.get("QUERY_STRING"):
        return False
    content_type = response.get("Content-Type", "").partition(";")[0].strip().lower()
    csrf_name = getattr(settings, "CSRF_COOKIE_NAME", "csrftoken")
    return (
        request.method in {"GET", "HEAD"}
        and response.status_code == 200
        and content_type == "text/html"
        and set(response.cookies.keys()) <= {csrf_name}
        and "private" not in cache_control_directives(response.get("Cache-Control", ""))
        and not _is_credential_bearing_request(request)
        and not _is_private_surface(request)
        and not request.META.get("HTTP_AUTHORIZATION")
        and ROUTE_CACHE_CLASSES.get(view, "") in _PUBLIC_HTML_CLASSES
    )


def _enable_public_edge_cache(request, response, view):
    # Positive TTLs start with query-free pages. The edge uses the same
    # boundary; an unkeyed input must never modify the shared response.
    directives = cache_control_directives(response.get("Cache-Control", ""))
    if (
        not request.is_secure()
        or request.META.get("QUERY_STRING")
        or _is_credential_bearing_request(request)
        or _is_private_surface(request)
        or response.has_header("WWW-Authenticate")
        or response.has_header("Pragma")
        # ``immutable`` names content-addressed bytes (a digest URL such as a
        # social card): the year-long ``max-age`` is also the edge TTL, so a
        # 60-second ``s-maxage`` must not shorten it.
        or directives.intersection({"no-cache", "s-maxage", "immutable"})
        or not cache_vary_fields(response.get("Vary", "")) <= PUBLIC_CACHE_VARY_FIELDS
    ):
        return
    cache_class = ROUTE_CACHE_CLASSES.get(view)
    content_type = response.get("Content-Type", "").partition(";")[0].strip().lower()
    public_html = cache_class in _PUBLIC_HTML_CLASSES and content_type in _EDGE_PAGE_CONTENT_TYPES
    public_pdf = cache_class == EDITORIAL_DETAIL and content_type == "application/pdf"
    public_image = cache_class == STABLE_RELEASE_ASSET and content_type.startswith("image/")
    if public_html and cache_class in _EDGE_TTL_BY_CLASS:
        if "must-revalidate" in directives:
            # Edge-cached public HTML uses s-maxage + stale-while-revalidate;
            # keeping must-revalidate with max-age=0 forces CloudFront to
            # revalidate with the origin on every request.
            kept = [
                d.strip()
                for d in response.get("Cache-Control", "").split(",")
                if d.strip() and d.strip().partition("=")[0].strip().casefold() != "must-revalidate"
            ]
            if kept:
                response["Cache-Control"] = ", ".join(kept)
            else:
                del response["Cache-Control"]
        if "max-age" not in directives:
            patch_cache_control(response, max_age=0)
        s_maxage = _EDGE_TTL_BY_CLASS[cache_class]
        stale_while_revalidate = (
            _EDGE_RETENTION_SECONDS - s_maxage
            if view in _QUIET_EDGE_VIEWS or getattr(response, QUIET_RESPONSE_ATTR, False)
            else _STALE_WHILE_REVALIDATE_SECONDS
        )
        stale_if_error = _STALE_IF_ERROR_SECONDS
        if (transition_at := getattr(response, PAGE_TRANSITION_AT_ATTR, None)) is not None:
            remaining = max(0, int(transition_at - time.time()))
            s_maxage = min(s_maxage, remaining)
            stale_while_revalidate = min(stale_while_revalidate, remaining - s_maxage)
            stale_if_error = min(stale_if_error, remaining - s_maxage)
        patch_cache_control(
            response,
            public=True,
            s_maxage=s_maxage,
            stale_while_revalidate=stale_while_revalidate,
            stale_if_error=stale_if_error,
        )
        # Standard downstream caches also need to separate authenticated
        # viewers. CloudFront does so before lookup in its viewer policy.
        patch_vary_headers(response, ("Cookie", "Authorization"))
    elif public_pdf:
        if "max-age" not in directives:
            patch_cache_control(response, max_age=300)
        s_maxage = _EDGE_TTL_BY_CLASS[EDITORIAL_DETAIL]
        patch_cache_control(
            response,
            public=True,
            s_maxage=s_maxage,
            stale_while_revalidate=_EDGE_RETENTION_SECONDS - s_maxage,
            stale_if_error=_STALE_IF_ERROR_SECONDS,
        )
    elif public_image:
        if "max-age" not in directives:
            patch_cache_control(response, max_age=_IMAGE_EDGE_TTL_SECONDS)
        patch_cache_control(
            response,
            public=True,
            s_maxage=_IMAGE_EDGE_TTL_SECONDS,
            stale_while_revalidate=_IMAGE_STALE_WHILE_REVALIDATE_SECONDS,
            stale_if_error=_STALE_IF_ERROR_SECONDS,
        )


def _enable_public_redirect_edge_cache(request, response, view):
    """Give a clean anonymous permanent redirect a shared edge lifetime.

    The redirect's own ``max-age`` stays for browsers.  Only a query-free
    ``GET``/``HEAD`` without any credential, cookie or private marker, from a
    shareable route class, qualifies; ``?ref=`` invite links and any other query
    never get a shared entry.
    """

    directives = cache_control_directives(response.get("Cache-Control", ""))
    if (
        request.method not in {"GET", "HEAD"}
        or response.status_code not in _EDGE_REDIRECT_STATUSES
        or not request.is_secure()
        or request.META.get("QUERY_STRING")
        or request.META.get("HTTP_AUTHORIZATION")
        or _is_credential_bearing_request(request)
        or _is_private_surface(request)
        or getattr(getattr(request, "user", None), "is_authenticated", False)
        or response.cookies
        or response.has_header("Set-Cookie")
        or request.META.get("CSRF_COOKIE_USED")
        or "public" not in directives
        or directives.intersection({"private", "no-store", "no-cache", "s-maxage"})
        or not cache_vary_fields(response.get("Vary", "")) <= PUBLIC_CACHE_VARY_FIELDS
        or view is None
        or ROUTE_CACHE_CLASSES.get(view, "") not in SHAREABLE_CACHE_CLASSES
        or not response_may_stay_shareable(request, response)
    ):
        return
    patch_cache_control(
        response,
        s_maxage=_REDIRECT_EDGE_TTL_SECONDS,
        stale_while_revalidate=_EDGE_RETENTION_SECONDS - _REDIRECT_EDGE_TTL_SECONDS,
        stale_if_error=_STALE_IF_ERROR_SECONDS,
    )
    patch_vary_headers(response, ("Cookie", "Authorization"))


def _conditional_public_html(request, response):
    """Answer a crawler's revalidation of shared public HTML with ``304``.

    Googlebot and the edge both revalidate a page they hold: with
    ``If-None-Match`` when they kept its ``ETag``, with ``If-Modified-Since``
    when they kept its ``Last-Modified``.  The ``ETag`` is a hash of the bytes
    (Django's own ``set_response_etag``), so it matches exactly when the page is
    unchanged.  ``Last-Modified`` is when the page cache stored those bytes; a
    page rendered outside the page cache carries only the ``ETag`` (intake
    a76a3764).  Only a response that already passed the shared-cache checks
    (``_public_success``) and got a shared lifetime reaches here.
    """

    if (
        getattr(response, "streaming", False)
        or response.status_code != 200
        or response.get("Content-Type", "").partition(";")[0].strip().lower()
        not in _EDGE_PAGE_CONTENT_TYPES
        or "s-maxage" not in cache_control_directives(response.get("Cache-Control", ""))
    ):
        return response
    if not response.has_header("ETag"):
        set_response_etag(response)
    stored_at = getattr(response, STORED_AT_ATTR, None)
    last_modified = None
    if isinstance(stored_at, (int, float)) and not response.has_header("Last-Modified"):
        last_modified = int(stored_at)
        response["Last-Modified"] = http_date(last_modified)
    return get_conditional_response(
        request, etag=response.get("ETag"), last_modified=last_modified, response=response
    )


class ApexCutoverMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        self.security = SecurityMiddleware(get_response)
        self.frames = XFrameOptionsMiddleware(get_response)

    def __call__(self, request):
        # get_host validates ALLOWED_HOSTS; forwarded or arbitrary host values
        # cannot activate the indexing exception.
        try:
            host = request.get_host().split(":", 1)[0].lower()
        except DisallowedHost:
            # Let the normal response boundary render and protect the denial.
            return self.get_response(request)
        if host == "www.datatalks.club":
            redirect: HttpResponse
            if request.method not in {"GET", "HEAD"}:
                redirect = HttpResponseNotAllowed(["GET", "HEAD"])
            elif has_sensitive_query_key(request):
                redirect = HttpResponseBadRequest()
            else:
                redirect = HttpResponsePermanentRedirect(
                    "https://datatalks.club" + request.get_full_path()
                )
            # Do not execute an unsafe view before refusing its request.
            apply_security_headers(redirect)
            apply_private_no_store(redirect)
            if not (300 <= redirect.status_code < 400):
                redirect["X-Robots-Tag"] = "noindex, nofollow"
            return self.frames.process_response(
                request, self.security.process_response(request, redirect)
            )
        response = self.get_response(request)
        if not getattr(settings, "APEX_CUTOVER_ENABLED", False):
            return response
        if host in {"datatalks.club", "courses.datatalks.club"} and (
            300 <= response.status_code < 400 or 500 <= response.status_code < 600
        ):
            if response.has_header("X-Robots-Tag"):
                del response["X-Robots-Tag"]
            if host == "datatalks.club":
                _enable_public_redirect_edge_cache(request, response, _matched_view(request))
            return response
        if host != "datatalks.club":
            return response
        view = _matched_view(request)
        if not _public_success(request, response, view):
            if _csrf_cookie_only_public_page(request, response, view):
                _lift_noindex(request, response)
            return response
        _enable_public_edge_cache(request, response, view)
        response = _conditional_public_html(request, response)
        if request.path == "/robots.txt":
            from core.views import PRODUCTION_ROBOTS_BODY, ROBOTS_CACHE_CONTROL

            response.content = PRODUCTION_ROBOTS_BODY
            # Production keeps NOINDEX on and the apex swaps the body here, so
            # the view's own cacheable header never reaches the apex response.
            response["Cache-Control"] = ROBOTS_CACHE_CONTROL
            if response.has_header("Content-Length"):
                response["Content-Length"] = str(len(response.content))
        _lift_noindex(request, response)
        return response
