"""Public routes of the social cards (mounted in ``content.public_urls`` and
``courses.urls``).

* ``<base>`` -- a 302 to ``<base>/<digest>.png``, the current picture;
* ``<base>/<digest>.png`` -- the PNG, rendered on its first request and
  cached for a year (the digest changes with the content); a digest that is
  no longer current redirects to the one that is.

``Server-Timing`` reports ``render`` (the resvg render of this response, 0 when
the stored picture was served) and ``stored-render`` (what drawing it cost).
"""

from __future__ import annotations

from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBase,
    HttpResponseNotAllowed,
    HttpResponseNotModified,
    HttpResponseRedirect,
)
from django.utils.http import parse_etags

from core.cache_policy import PUBLIC_SHORT_CACHE_CONTROL
from core.middleware import mark_cookie_independent

from .store import resolve_social_image_request
from .subjects import image_path, shared_card_digest

#: A digest URL names immutable bytes; browsers and the edge may keep them a year.
IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"


def _redirect(path: str) -> HttpResponse:
    response = HttpResponseRedirect(path)
    # Short: the target changes whenever the subject's content does.
    response["Cache-Control"] = PUBLIC_SHORT_CACHE_CONTROL
    return response


def _etag_matches(request: HttpRequest, etag: str) -> bool:
    header = request.META.get("HTTP_IF_NONE_MATCH")
    if not header:
        return False
    tags = parse_etags(header)
    return "*" in tags or any(tag.removeprefix("W/") == etag for tag in tags)


def social_redirect(request: HttpRequest, kind: str, key: str) -> HttpResponse:
    if request.method not in {"GET", "HEAD"}:
        return HttpResponseNotAllowed(("GET", "HEAD"))
    current = shared_card_digest(kind, key)
    if current is None:
        raise Http404
    return _redirect(image_path(kind, key, current))


def social_image(request: HttpRequest, kind: str, key: str, digest: str) -> HttpResponseBase:
    if request.method not in {"GET", "HEAD"}:
        return HttpResponseNotAllowed(("GET", "HEAD"))
    etag = f'"{digest}"'
    etag_matched = _etag_matches(request, etag)
    resolved = resolve_social_image_request(kind, key, digest, want_body=not etag_matched)
    if resolved is None:
        raise Http404
    if resolved.current_digest != digest:
        return _redirect(image_path(kind, key, resolved.current_digest))
    if etag_matched:
        not_modified = HttpResponseNotModified()
        not_modified["Cache-Control"] = IMMUTABLE_CACHE_CONTROL
        not_modified["ETag"] = etag
        return mark_cookie_independent(not_modified)
    stored = resolved.stored
    if stored is None:
        raise Http404
    response = HttpResponse(stored.png, content_type="image/png")
    response["Cache-Control"] = IMMUTABLE_CACHE_CONTROL
    response["ETag"] = etag
    response["Content-Length"] = str(len(stored.png))
    response["Server-Timing"] = (
        f"render;dur={stored.render_ms if stored.created else 0}, "
        f"stored-render;dur={stored.render_ms}"
    )
    return mark_cookie_independent(response)
