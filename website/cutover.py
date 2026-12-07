"""Host-scoped indexing and shared-cache policy for the public apex."""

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
from django.utils.cache import patch_cache_control, patch_vary_headers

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

_PUBLIC_HTML_CLASSES = frozenset({EDITORIAL_DETAIL, PUBLIC_HUB_FEED, PUBLIC_CATALOG_DETAIL})
# Per-class edge TTLs (spec 02):
# - EDITORIAL_DETAIL (600 s): articles, podcasts, books, wiki, docs, FAQ, and
#   course family pages change only on content sync or editorial edits; 10 min
#   cuts origin refreshes 10x vs 60 s while bounding staleness.
# - PUBLIC_HUB_FEED (300 s): home, hubs, feeds, and event pages update more
#   often when events are published or edited; 5 min cuts origin hits 5x while
#   keeping newly published events visible quickly.
# - PUBLIC_CATALOG_DETAIL (300 s): course list, cohort overview, shared modules
#   and lessons, and galleries change infrequently for anonymous readers
#   (logged-in learners bypass the edge).
_EDGE_TTL_BY_CLASS: dict[str, int] = {
    EDITORIAL_DETAIL: 600,
    PUBLIC_HUB_FEED: 300,
    PUBLIC_CATALOG_DETAIL: 300,
}
_STALE_WHILE_REVALIDATE_SECONDS = 300
_STALE_IF_ERROR_SECONDS = 86400
_IMAGE_EDGE_TTL_SECONDS = 86400
_IMAGE_STALE_WHILE_REVALIDATE_SECONDS = 604800


def _matched_view(request):
    match = getattr(request, "resolver_match", None)
    override = getattr(request, "cache_view_override", None)
    if override:
        return override
    if match is None:
        # An anonymous page-cache hit returns before Django resolves the URL,
        # so resolve it here; otherwise cached public pages stay noindex.
        try:
            match = resolve(request.path_info)
        except Resolver404:
            match = None
    return _resolved_view_path(match)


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
    public_html = cache_class in _PUBLIC_HTML_CLASSES and content_type == "text/html"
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
        patch_cache_control(
            response,
            public=True,
            s_maxage=_EDGE_TTL_BY_CLASS[cache_class],
            stale_while_revalidate=_STALE_WHILE_REVALIDATE_SECONDS,
            stale_if_error=_STALE_IF_ERROR_SECONDS,
        )
        # Standard downstream caches also need to separate authenticated
        # viewers. CloudFront does so before lookup in its viewer policy.
        patch_vary_headers(response, ("Cookie", "Authorization"))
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
            return response
        if host != "datatalks.club":
            return response
        view = _matched_view(request)
        if not _public_success(request, response, view):
            if _csrf_cookie_only_public_page(request, response, view) and response.has_header(
                "X-Robots-Tag"
            ):
                del response["X-Robots-Tag"]
            return response
        _enable_public_edge_cache(request, response, view)
        if request.path == "/robots.txt":
            from core.views import PRODUCTION_ROBOTS_BODY

            response.content = PRODUCTION_ROBOTS_BODY
            if response.has_header("Content-Length"):
                response["Content-Length"] = str(len(response.content))
        if response.has_header("X-Robots-Tag"):
            del response["X-Robots-Tag"]
        return response
