"""Viewer class and page-cache outcome for the gunicorn access log.

The access log is the real-traffic latency record (shipped to VictoriaLogs on
the host; see ``_docs/runbooks/website-response-times.md``), but on its own it
cannot tell a logged-in reader from an anonymous one, nor a page-cache hit
from a cold render.  This middleware writes two coarse, non-identifying
labels into the WSGI environ, which Django exposes as ``request.META``; the
access format reads them back through gunicorn's ``%({name}e)s`` atoms.  No
header, cookie value or user id reaches the log.

``auth``:
    ``user``    -- the request resolved to an authenticated user;
    ``session`` -- it carried a session or CSRF cookie but no user (a stale or
                   anonymous session);
    ``anon``    -- neither.
``pcache`` (set by ``core.page_cache``): ``hit``, ``stale``, ``miss`` or ``bypass``;
``limited`` when ``core.anonymous_rate_limit`` refused the request with 429.

Requests answered before this middleware runs (static files, health probes,
apex redirects) log ``-`` for both.

Two further labels serve the response-time report (t4291u), which splits real
latency into logged-in vs anonymous:

``route``:
    the URL *template* (``/courses/<slug:slug>/``), never the concrete path, so
    per-request values (slugs, tokens) cannot reach the label and cardinality
    stays bounded.  ``unmatched`` for a 404 with no route.  Static files are
    answered by WhiteNoise before Django; the logger labels them
    ``/static/*`` (``core.gunicorn_logging``).
``authenticated``:
    ``true`` when the request carried the Django session cookie or resolved to
    an authenticated user, else ``false``.  Only the cookie's presence counts,
    never its value.  For requests that never reach this middleware (static
    files) the logger applies the same cookie test, as no user is resolved.

Three more make crawler traffic measurable (intake a76a3764):

``ua``:
    the coarse client family from ``core.redirect_usage.classify_user_agent``
    (``googlebot``, ``bingbot``, ``dotbot``, ``chrome``, ``other-bot`` ...),
    never the raw User-Agent.
``edge``:
    the CloudFront partition the edge function chose (``public`` or
    ``private``; ``none`` when the request did not come through it), never the
    per-request private id.  ``private`` explains why a request could not be
    an edge hit.
``qs``:
    ``1`` when the request carried a query string, else ``0`` -- never the
    query itself.
``qk`` (intake 9da950e8):
    the query parameter *names*, sorted and comma-joined (``cohort,utm_source``),
    never a value; ``-`` without a query.  A name that could itself carry data
    (a bare ``?token``, too long, digit-heavy, anything but letters, digits
    and ``_``) is logged as ``?``, and more than
    eight names end in ``+``.  It shows which parameters push anonymous
    requests past the page cache and the edge.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import unquote_plus

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.urls import Resolver404, resolve
from django.utils.functional import LazyObject

AUTH_ENVIRON_KEY = "dtc.auth"
PAGE_CACHE_ENVIRON_KEY = "dtc.pcache"
ROUTE_ENVIRON_KEY = "dtc.route"
AUTHENTICATED_ENVIRON_KEY = "dtc.authenticated"
USER_AGENT_FAMILY_ENVIRON_KEY = "dtc.ua"
EDGE_PARTITION_ENVIRON_KEY = "dtc.edge"
QUERY_PRESENT_ENVIRON_KEY = "dtc.qs"
QUERY_NAMES_ENVIRON_KEY = "dtc.qk"
QUERY_NAMES_LIMIT = 8
_SAFE_QUERY_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,23}")
UNMATCHED_ROUTE = "unmatched"


def route_template(request: HttpRequest) -> str:
    """The matched URL pattern, with a leading slash; no concrete values."""

    match = getattr(request, "resolver_match", None)
    if match is None and request.META.get("dtc.unresolved"):
        return UNMATCHED_ROUTE  # core.page_cache already failed to resolve it
    if match is None:
        # A page-cache hit answers before URL resolution; resolve for the label.
        try:
            match = resolve(request.path_info)
        except Resolver404:
            return UNMATCHED_ROUTE
    route = getattr(match, "route", None)
    if not isinstance(route, str):
        return UNMATCHED_ROUTE
    return "/" + route.lstrip("/")


def viewer_class(request: HttpRequest) -> str:
    user = getattr(request, "user", None)
    session_cookie = getattr(settings, "SESSION_COOKIE_NAME", "sessionid")
    csrf_cookie = getattr(settings, "CSRF_COOKIE_NAME", "csrftoken")
    has_session_cookie = session_cookie in request.COOKIES or csrf_cookie in request.COOKIES
    # Only resolve the (lazy) user when a cookie could make it authenticated,
    # so anonymous cookie-free reads never pay a session lookup for logging.
    if has_session_cookie and user is not None and user.is_authenticated:
        return "user"
    return "session" if has_session_cookie else "anon"


def is_authenticated(request: HttpRequest, viewer: str) -> bool:
    """The ``authenticated`` label: a session cookie is present or a user resolved."""

    session_cookie = getattr(settings, "SESSION_COOKIE_NAME", "sessionid")
    if viewer == "user" or session_cookie in request.COOKIES:
        return True
    user = getattr(request, "user", None)
    if isinstance(user, LazyObject):
        # Django caches session users when resolved. Logging must not resolve them.
        user = getattr(request, "_cached_user", None)
    return bool(user is not None and user.is_authenticated)


def edge_partition(request: HttpRequest) -> str:
    """``public``, ``private`` or ``none``: the edge function's cache partition."""

    value = request.META.get("HTTP_X_DTC_CACHE_PARTITION", "")
    if not value:
        return "none"
    if value.startswith("public-"):
        return "public"
    if value.startswith("private-"):
        return "private"
    return "other"


def _loggable_name(raw: str) -> str:
    name = unquote_plus(raw)
    if _SAFE_QUERY_NAME.fullmatch(name) and sum(char.isdigit() for char in name) < 4:
        return name
    return "?"


def query_names(query_string: str) -> str:
    """The parameter names of ``query_string`` for the ``qk`` label; never values."""

    if not query_string:
        return "-"
    # A bare ``?token`` has no ``=``: its "name" is data, so it is masked.
    names = sorted(
        {
            _loggable_name(pair.split("=", 1)[0]) if "=" in pair else "?"
            for pair in query_string.replace(";", "&").split("&")
            if pair
        }
    )
    if not names:
        return "?"
    if len(names) > QUERY_NAMES_LIMIT:
        return ",".join(names[:QUERY_NAMES_LIMIT]) + ",+"
    return ",".join(names)


def crawler_labels(request: HttpRequest) -> dict[str, str]:
    """The ``ua``, ``edge``, ``qs`` and ``qk`` labels; coarse and non-identifying."""

    from core.redirect_usage import classify_user_agent

    _ua_class, family = classify_user_agent(request.META.get("HTTP_USER_AGENT"))
    return {
        USER_AGENT_FAMILY_ENVIRON_KEY: family,
        EDGE_PARTITION_ENVIRON_KEY: edge_partition(request),
        QUERY_PRESENT_ENVIRON_KEY: "1" if request.META.get("QUERY_STRING") else "0",
        QUERY_NAMES_ENVIRON_KEY: query_names(request.META.get("QUERY_STRING", "")),
    }


class AccessLogContextMiddleware:
    """Label each request's viewer class for the access log."""

    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        try:
            viewer = viewer_class(request)
        except Exception:  # Logging context must never fail a response.
            viewer = "unknown"
        request.META[AUTH_ENVIRON_KEY] = viewer
        try:
            authenticated = is_authenticated(request, viewer)
        except Exception:
            authenticated = viewer == "user"
        request.META[AUTHENTICATED_ENVIRON_KEY] = "true" if authenticated else "false"
        try:
            request.META[ROUTE_ENVIRON_KEY] = route_template(request)
        except Exception:
            request.META[ROUTE_ENVIRON_KEY] = UNMATCHED_ROUTE
        try:
            request.META.update(crawler_labels(request))
        except Exception:  # Logging context must never fail a response.
            pass
        return response
