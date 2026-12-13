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
    HttpResponseNotAllowed,
    HttpResponseRedirect,
)

from core.cache_policy import PUBLIC_SHORT_CACHE_CONTROL

from .store import get_or_render, get_stored_by_digest
from .subjects import KINDS, card_for, image_path, shared_card_digest

#: A digest URL names immutable bytes; browsers and the edge may keep them a year.
IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"


def _redirect(path: str) -> HttpResponse:
    response = HttpResponseRedirect(path)
    # Short: the target changes whenever the subject's content does.
    response["Cache-Control"] = PUBLIC_SHORT_CACHE_CONTROL
    return response


def _card(kind: str, key: str):
    if kind not in KINDS:
        raise Http404
    card = card_for(kind, key)
    if card is None:
        raise Http404
    return card


def social_redirect(request: HttpRequest, kind: str, key: str) -> HttpResponse:
    if request.method not in {"GET", "HEAD"}:
        return HttpResponseNotAllowed(("GET", "HEAD"))
    current = shared_card_digest(kind, key)
    if current is None:
        raise Http404
    return _redirect(image_path(kind, key, current))


def social_image(request: HttpRequest, kind: str, key: str, digest: str) -> HttpResponse:
    if request.method not in {"GET", "HEAD"}:
        return HttpResponseNotAllowed(("GET", "HEAD"))
    current = shared_card_digest(kind, key)
    if current is None:
        raise Http404
    if digest != current:
        return _redirect(image_path(kind, key, current))
    stored = get_stored_by_digest(digest)
    if stored is None:
        card = _card(kind, key)
        stored = get_or_render(kind, key, card)
    response = HttpResponse(stored.png, content_type="image/png")
    response["Cache-Control"] = IMMUTABLE_CACHE_CONTROL
    response["Content-Length"] = str(len(stored.png))
    response["Server-Timing"] = (
        f"render;dur={stored.render_ms if stored.created else 0}, "
        f"stored-render;dur={stored.render_ms}"
    )
    return response
