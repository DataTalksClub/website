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
"""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.http import HttpRequest, HttpResponse

AUTH_ENVIRON_KEY = "dtc.auth"
PAGE_CACHE_ENVIRON_KEY = "dtc.pcache"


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
            request.META[AUTH_ENVIRON_KEY] = viewer_class(request)
        except Exception:  # Logging context must never fail a response.
            request.META[AUTH_ENVIRON_KEY] = "unknown"
        return response
