import json
import os
from collections.abc import Callable

from community_base.kernel.context import (
    bind_context,
    external_context_id_or_new,
    is_safe_external_context_id,
    reset_context,
)
from django.conf import settings
from django.core.handlers.wsgi import LimitedStream
from django.http import HttpRequest, HttpResponse, HttpResponsePermanentRedirect, JsonResponse
from django.http.response import HttpResponseBase
from django.middleware.common import CommonMiddleware

from core.cache_policy import (
    PERMANENT_REDIRECT,
    PRIVATE_DYNAMIC,
    PUBLIC_NOT_FOUND,
    QUERY_ALLOWLISTS,
    ROUTE_CACHE_CLASSES,
    SHAREABLE_CACHE_CLASSES,
    cache_control_directives,
    request_query_keys,
)
from core.request_cache import bind_request_memo, reset_request_memo
from core.security import MAX_REQUEST_BODY_BYTES
from core.sensitive_query import has_sensitive_query_key
from core.source_policy import ANALYTICS_COOKIE_PREFIXES, UMAMI_ORIGIN

PRIVATE_PREFIXES = (
    "/accounts/",
    "/admin/",
    "/api/",
    "/auth/logout/",
    "/cadmin/",
    "/host/streams/",
    "/internal/jobs/",
    "/internal/mail/",
    "/studio/",
)
PRIVATE_ROUTE_NAMES = frozenset(
    {
        "public-event-registration-card",
        "download_file",
        "legacy_download_file",
        "dashboard",
        "enrollment",
        "homework_submissions",
        "leaderboard_complaint",
        "leaderboard_score_breakdown",
        "project_submissions",
        "project_results",
        "projects_eval",
        "projects_eval_add",
        "projects_eval_delete",
        "projects_eval_submit",
        "registration_campaign",
        "update_enrollment_toggle",
        # These carry the same privacy class as the legacy names above;
        # every learner-specific operation is private whichever route name
        # served it.
        "cohort_dashboard",
        "cohort_enrollment",
        "cohort_homework_submissions",
        "cohort_leaderboard_complaint",
        "cohort_leaderboard_score_breakdown",
        "cohort_project_submissions",
        "cohort_project_results",
        "cohort_project_criteria",
        "cohort_projects_eval",
        "cohort_projects_eval_add",
        "cohort_projects_eval_delete",
        "cohort_projects_eval_submit",
        "cohort_update_enrollment_toggle",
        # One member's year in review, readable by that member and by staff.
        "user_wrapped",
    }
)
ALB_READINESS_PATH = "/health/ready"
ROBOTS_HEADER_VALUE = "noindex, nofollow"
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; base-uri 'self'; object-src 'none'; frame-ancestors 'none'; "
        # Social sign-in posts to the site, which redirects to the provider;
        # browsers apply form-action to that redirect, so the providers'
        # authorize hosts must be allowed or the buttons silently do nothing.
        # The Slack invite does the same: its POST redirects to join.slack.com,
        # which redirects to the workspace host. Chromium and WebKit refused
        # that redirect after the server had already recorded the invite as
        # used, so the applicant never reached Slack (``*.`` does not cover
        # the bare slack.com the sign-in uses, so both stay listed).
        "form-action 'self' https://accounts.google.com https://github.com https://slack.com "
        "https://*.slack.com; "
        f"script-src 'self' 'unsafe-inline' {UMAMI_ORIGIN}; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data: https:; font-src 'self' data:; "
        f"connect-src 'self' {UMAMI_ORIGIN}; "
        # Podcast episodes play their own audio file: the feed's anchor.fm
        # link, which redirects to the host's CloudFront bucket.
        "media-src 'self' https://anchor.fm https://d3ctxlq1ktw2nl.cloudfront.net; "
        "frame-src https://www.youtube.com https://www.youtube-nocookie.com "
        "https://creators.spotify.com https://open.spotify.com"
    ),
    "Permissions-Policy": (
        "accelerometer=(), camera=(), geolocation=(), gyroscope=(), microphone=(), "
        "payment=(), usb=()"
    ),
    "Referrer-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}
_CORS_HEADERS = frozenset(
    {
        "access-control-allow-origin",
        "access-control-allow-credentials",
        "access-control-allow-headers",
        "access-control-allow-methods",
        "access-control-expose-headers",
        "access-control-max-age",
    }
)
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_CREDENTIAL_HEADER_NAMES = frozenset(
    {
        "Authorization",
        "X-CSRFToken",
        "X-Preview-Token",
        "X-Management-Token",
    }
)
# These cookies are documented, non-credential preferences or client-side
# analytics identifiers that Django never reads.  Every other viewer cookie is
# treated as unknown credential-like state and is private.
# ``dtc_event_reg`` only tells the event page's script to fetch the browser's
# own registration card (``content.public_views.EVENT_REGISTRATION_MARKER_
# COOKIE``); it names nobody and no view reads it to render.
_ANONYMOUS_COOKIE_NAMES = frozenset({"browser_timezone", "dtc_analytics_consent", "dtc_event_reg"})


def _is_anonymous_cookie(name: str) -> bool:
    if name in _ANONYMOUS_COOKIE_NAMES or name == getattr(
        settings, "CSRF_COOKIE_NAME", "csrftoken"
    ):
        return True
    lowered = name.casefold()
    return any(
        lowered == prefix or lowered.startswith(prefix) for prefix in ANALYTICS_COOKIE_PREFIXES
    )


def apply_security_headers(response: HttpResponse) -> None:
    """Apply the non-identity browser policy to every response path."""

    for name, value in SECURITY_HEADERS.items():
        response.setdefault(name, value)
    # CORS is deny-by-default.  Route-specific trusted-origin behavior would
    # be an owning product decision, so no presentation route may accidentally
    # opt in merely by returning a header from a third-party helper.
    for name in tuple(response.headers):
        if name.casefold() in _CORS_HEADERS:
            del response[name]


def _sanitize_mutation_error(request: HttpRequest, response: HttpResponse) -> HttpResponse:
    """Remove attacker-controlled field names from API mutation errors."""

    if not request.path_info.startswith("/api/") or response.status_code < 400:
        return response
    if not response.headers.get("Content-Type", "").startswith("application/json"):
        return response
    try:
        payload = json.loads(response.content)
    except (TypeError, ValueError, UnicodeDecodeError):
        return response
    code = payload.get("code") if isinstance(payload, dict) else None
    error = payload.get("error") if isinstance(payload, dict) else None
    nested_code = error.get("code") if isinstance(error, dict) else None
    selected_code = code or nested_code
    if selected_code not in {"invalid_field", "invalid_date_format", "invalid_json"}:
        return response
    if isinstance(error, dict):
        error["message"] = "The request contains an invalid field."
        error.pop("fields", None)
    elif isinstance(payload, dict):
        payload["error"] = "The request contains an invalid field."
        payload.pop("details", None)
    replacement = JsonResponse(payload, status=response.status_code)
    for name in ("Allow", "WWW-Authenticate", "X-Request-ID", "X-Correlation-ID"):
        if name in response.headers:
            replacement[name] = response.headers[name]
    return replacement


class RequestBoundaryMiddleware:
    """Reject oversized bodies before parsers, auth, or domain services run."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:

        if request.method in _BODY_METHODS:
            raw_length: str | bytes | int | None = request.META.get("CONTENT_LENGTH")
            if raw_length is None or raw_length == "":
                length_missing = True
                content_length = None
            else:
                length_missing = False
                try:
                    content_length = int(raw_length)
                except (TypeError, ValueError):
                    content_length = None
            if content_length is not None and content_length < 0:
                content_length = None
                length_missing = False
            limit = MAX_REQUEST_BODY_BYTES
            if content_length is not None and content_length > limit:
                return self._too_large()
            stream_seekable, stream_size = self._seekable_stream_size(request)
            if stream_seekable:
                # ASGIHandler buffers into a seekable SpooledTemporaryFile.  A
                # client can still understate Content-Length, so compare the
                # buffered size before Django or an owning parser reads it.
                if stream_size is None or stream_size > limit:
                    return self._too_large()
                if content_length is not None and stream_size > content_length:
                    return self._too_large()
            elif content_length is None:
                # WSGI/streaming bodies without a trustworthy length cannot be
                # bounded without consuming an untrusted stream.  Reject them
                # before parsers; ASGI seekable bodies take the safe path above.
                stream = getattr(request, "_stream", None)
                if not (
                    length_missing
                    and isinstance(stream, LimitedStream)
                    and stream.limit == 0
                    and not request.META.get("HTTP_TRANSFER_ENCODING")
                ):
                    return self._too_large()

        return self.get_response(request)

    @staticmethod
    def _seekable_stream_size(request: HttpRequest) -> tuple[bool, int | None]:
        """Inspect and replay a seekable request stream without reading it.

        Django's ASGI handler hands middleware a seekable spooled file, while
        WSGI commonly exposes a non-seekable ``LimitedStream``.  Returning the
        seekability bit separately lets the caller fail closed for unknown
        lengths on streaming WSGI requests while preserving the normal trusted
        Content-Length path.
        """

        stream = getattr(request, "_stream", None)
        if stream is None:
            return False, None
        try:
            if not stream.seekable():
                return False, None
            position = stream.tell()
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(position)
        except (AttributeError, OSError, TypeError, ValueError):
            return True, None
        if not isinstance(size, int) or size < 0:
            return True, None
        return True, size

    @staticmethod
    def _too_large() -> JsonResponse:
        response = JsonResponse(
            {"error": "Request body exceeds the configured limit."},
            status=413,
        )
        response["Cache-Control"] = "private, no-store, max-age=0"
        return response


class ReadinessProbeCommonMiddleware(CommonMiddleware):
    """Skip dynamic ALB target-host validation only for the readiness probe."""

    def process_request(self, request: HttpRequest) -> HttpResponsePermanentRedirect | None:
        if request.path_info == ALB_READINESS_PATH:
            return None
        return super().process_request(request)


class RequestCacheMiddleware:
    """Bind one memo dict for catalogue stamps and derived reads per request.

    The readers (``content.catalogue.synced_stamp``,
    ``content.wiki_reader.wiki_sync_stamp``, ``events.queries``,
    ``content.event_content.event_groups``) collapse their repeated cheap
    aggregates through ``core.request_cache.memoized``.  The dict lives on a
    ``ContextVar`` bound here and reset here, so entries never cross
    requests, threads, or async tasks.  Only stamps and small tuples derived
    from already-cached rows are memoized -- never the records themselves --
    so the stamp-keyed ``lru_cache`` invalidation contract is unchanged: a
    sync moves the stamp and the next request rebuilds.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        token = bind_request_memo(request.path_info if request.method in ("GET", "HEAD") else None)
        try:
            return self.get_response(request)
        finally:
            reset_request_memo(token)


class RequestIdMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        supplied = request.headers.get("X-Request-ID", "")
        request_id = external_context_id_or_new(supplied)
        supplied_correlation = request.headers.get("X-Correlation-ID", "")
        correlation_id = (
            supplied_correlation
            if is_safe_external_context_id(supplied_correlation)
            else request_id
        )
        request.request_id = request_id  # type: ignore[attr-defined]
        request.correlation_id = correlation_id  # type: ignore[attr-defined]
        tokens = bind_context(request_id=request_id, correlation_id=correlation_id)
        try:
            response = self.get_response(request)
            response["X-Request-ID"] = request_id
            response["X-Correlation-ID"] = correlation_id
            return response
        finally:
            reset_context(tokens)


def _is_credential_bearing_request(request: HttpRequest) -> bool:
    user = getattr(request, "user", None)
    if bool(user is not None and user.is_authenticated):
        return True
    # Fail closed when an earlier middleware short-circuits before Django can
    # resolve the principal (notably SecurityMiddleware and WhiteNoise), and
    # for viewer-supplied credentials that do not establish a Django user.
    if any(request.headers.get(name) for name in _CREDENTIAL_HEADER_NAMES):
        return True
    session_cookie_name = getattr(settings, "SESSION_COOKIE_NAME", "sessionid")
    if session_cookie_name in request.COOKIES:
        return True
    # Only documented non-credential preferences, analytics cookies, and
    # csrftoken (which carries no user identity and is never read by public
    # cacheable views) are anonymous-safe.  Any other cookie is unknown
    # credential-like state and must not share a response.
    return any(not _is_anonymous_cookie(name) for name in request.COOKIES)


def _is_private_surface(request: HttpRequest) -> bool:
    if getattr(request, "private_response_required", False):
        return True
    if any(
        request.path == prefix.removesuffix("/") or request.path.startswith(prefix)
        for prefix in PRIVATE_PREFIXES
    ):
        return True
    match = getattr(request, "resolver_match", None)
    if match is None:
        return False
    if match.url_name in PRIVATE_ROUTE_NAMES:
        return True
    # Adopted assignment pages remain readable anonymously, but any mutating
    # request is learner-specific even when its view returns a safe denial.
    return request.method not in {"GET", "HEAD", "OPTIONS"} and match.url_name in {
        "homework",
        "project",
        "cohort_homework",
        "cohort_project",
    }


def apply_private_no_store(response: HttpResponse) -> None:
    """Overwrite shared-cache directives while retaining harmless directives."""

    retained: list[str] = []
    for raw_directive in response.headers.get("Cache-Control", "").split(","):
        directive = raw_directive.strip()
        name = directive.partition("=")[0].strip().casefold()
        if not directive or name in {
            "public",
            "private",
            "no-store",
            "max-age",
            "s-maxage",
            "stale-while-revalidate",
            "stale-if-error",
        }:
            continue
        retained.append(directive)
    retained.extend(("private", "no-store", "max-age=0"))
    response["Cache-Control"] = ", ".join(retained)


_ERROR_CACHE_VETO_STATUSES = frozenset({400, 401, 403, 405, 409, 429})
_SHAREABLE_METHODS = frozenset({"GET", "HEAD"})
# Alias redirects for the reviewed one-hop contract may be mounted on
# hybrid hub/detail views (stale event slugs), so the response shape, not
# only the registry class, carries the redirect query contract.
_REDIRECT_CACHE_STATUSES = frozenset({301, 302, 308})


def _resolved_view_path(match: object) -> str | None:
    """Return the registry key of the route that produced the response."""

    func = getattr(match, "func", None)  # type: ignore[attr-defined]
    if func is None:
        return None
    view_class = getattr(func, "view_class", None)
    if view_class is not None:
        return f"{view_class.__module__}.{view_class.__name__}"
    module = getattr(func, "__module__", None)
    name = getattr(func, "__name__", None)
    if not module or not name:
        return None
    return f"{module}.{name}"


def request_view_path(request: HttpRequest) -> str | None:
    """The registry key of the view that answered, honouring a dispatcher's override.

    One URL shape can name two kinds of page (``/courses/<family>/<segment>`` is a shared
    module or a cohort).  The dispatching view records the page it actually rendered in
    ``request.cache_view_override`` so the registry classifies that page, not the dispatcher.
    """

    override = getattr(request, "cache_view_override", None)
    if override:
        return override
    return _resolved_view_path(getattr(request, "resolver_match", None))


def response_may_stay_shareable(request: HttpRequest, response: HttpResponse) -> bool:
    """Apply spec 02's final cache veto to a finished response.

    Only eligible ``GET``/``HEAD`` responses of registered public routes may
    keep the cache directives their view set; every unregistered route and
    every unsafe response characteristic — error status, ``Set-Cookie``,
    ``Vary: *``, an unregistered query variant, an unsafe method — is forced
    to the private policy.  A response that already declared itself private is
    left byte-identical: the guard only ever removes shareability, never adds
    directives.  Responses that never resolved a Django view (WhiteNoise
    static short-circuits, middleware rejections) stay untouched on success
    because the registry contract covers Django routes; their failure statuses
    are still vetoed below.
    """

    existing = {
        directive.partition("=")[0].strip().casefold()
        for directive in response.headers.get("Cache-Control", "").split(",")
    }
    if "no-store" in existing or "private" in existing:
        return True
    if request.method not in _SHAREABLE_METHODS:
        return False
    status = response.status_code
    if status in _ERROR_CACHE_VETO_STATUSES or status >= 500:
        return False
    if response.cookies or response.has_header("Set-Cookie"):
        return False
    if request.META.get("CSRF_COOKIE_USED"):
        return False
    vary_tokens = {token.strip() for token in response.headers.get("Vary", "").split(",")}
    if "*" in vary_tokens:
        return False
    view_path = request_view_path(request)
    if status == 404:
        cache_class = PUBLIC_NOT_FOUND
    elif view_path is None:
        return True
    else:
        cache_class = ROUTE_CACHE_CLASSES.get(view_path, PRIVATE_DYNAMIC)
    if cache_class not in SHAREABLE_CACHE_CLASSES:
        return False
    if cache_class == PERMANENT_REDIRECT or status in _REDIRECT_CACHE_STATUSES:
        return True
    # A shareable view absent from the grammar map admits no query (its
    # canonical path is the whole contract); an unmatched 404 admits none
    # either, so a missing view can only make the query fail the check.
    allowlist = (
        QUERY_ALLOWLISTS.get(view_path, frozenset()) if view_path is not None else frozenset()
    )
    return request_query_keys(request.META.get("QUERY_STRING", "")) <= allowlist


#: Response attribute a view sets when its bytes cannot depend on any cookie
#: (``mark_cookie_independent``).
COOKIE_INDEPENDENT_ATTRIBUTE = "cookie_independent"


def mark_cookie_independent(response: HttpResponseBase) -> HttpResponseBase:
    """Declare that ``response``'s bytes are the same for every cookie.

    ``SessionMiddleware`` adds ``Vary: Cookie`` whenever anything touched the
    session during the request (authentication resolves ``request.user`` on
    every request), so public images were sent with ``Vary: Cookie``.  A
    marked response leaves ``ResponsePolicyMiddleware`` without ``Cookie`` in
    ``Vary`` unless it sets a cookie itself or is private (intake ba090043).
    """

    setattr(response, COOKIE_INDEPENDENT_ATTRIBUTE, True)
    return response


def _drop_cookie_vary(response: HttpResponseBase) -> None:
    if not getattr(response, COOKIE_INDEPENDENT_ATTRIBUTE, False):
        return
    if response.cookies or response.has_header("Set-Cookie"):
        return
    if cache_control_directives(response.get("Cache-Control", "")).intersection(
        {"private", "no-store"}
    ):
        return
    tokens = [token.strip() for token in response.get("Vary", "").split(",") if token.strip()]
    kept = [token for token in tokens if token.casefold() != "cookie"]
    if len(kept) == len(tokens):
        return
    if kept:
        response["Vary"] = ", ".join(kept)
    else:
        del response["Vary"]


class ResponsePolicyMiddleware:
    """Apply environment and privacy policy after every inner response path."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        response = _sanitize_mutation_error(request, response)
        apply_security_headers(response)
        private_surface = _is_private_surface(request)
        if settings.NOINDEX or private_surface:
            # Assignment replaces a downstream value instead of appending a second field.
            response["X-Robots-Tag"] = ROBOTS_HEADER_VALUE
        # A credential-shaped query key makes the URL itself private, whatever
        # the anonymous viewer's cookies say, so no view can publish it.
        if (
            has_sensitive_query_key(request)
            or _is_credential_bearing_request(request)
            or private_surface
        ):
            apply_private_no_store(response)
        elif not response_may_stay_shareable(request, response):
            # Spec 02's route registry: an unclassified route, an unregistered
            # query variant, or an unsafe response characteristic is private,
            # never implicitly public.
            apply_private_no_store(response)
        _drop_cookie_vary(response)
        return response
