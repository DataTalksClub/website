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
``pcache`` (set by ``core.page_cache``): ``hit``, ``miss`` or ``bypass``.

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
    ``true`` when the request resolved to an authenticated user, else ``false``.
    For requests that never reach this middleware (static files) the logger
    falls back to the presence of a session cookie, as no user is resolved.
"""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.urls import Resolver404, resolve

AUTH_ENVIRON_KEY = "dtc.auth"
PAGE_CACHE_ENVIRON_KEY = "dtc.pcache"
ROUTE_ENVIRON_KEY = "dtc.route"
AUTHENTICATED_ENVIRON_KEY = "dtc.authenticated"
UNMATCHED_ROUTE = "unmatched"


def route_template(request: HttpRequest) -> str:
    """The matched URL pattern, with a leading slash; no concrete values."""

    match = getattr(request, "resolver_match", None)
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
        request.META[AUTHENTICATED_ENVIRON_KEY] = "true" if viewer == "user" else "false"
        try:
            request.META[ROUTE_ENVIRON_KEY] = route_template(request)
        except Exception:
            request.META[ROUTE_ENVIRON_KEY] = UNMATCHED_ROUTE
        return response
