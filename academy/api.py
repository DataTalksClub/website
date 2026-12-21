"""The Academy forms' JSON endpoints and the syllabus download.

``POST /academy/api/signup`` and ``POST /academy/api/confirm`` take the JSON
bodies ``academy.js`` sends and answer ``{"ok": true}`` or ``{"ok": false,
"error": ...}`` (``academy.signups`` holds the logic).  They are called with
``fetch`` from the Academy pages only: a request must come from this site's
own origin, carry a JSON body of at most 8 KB and set no cookie, so the
editorial pages that hold the forms stay publicly cacheable and need no CSRF
cookie.  Every response is ``private, no-store`` and ``noindex``.

``GET /academy/syllabus/<program>-<lang>.pdf?token=`` is the link in the
syllabus email: the full syllabus -- the finished file the content repository
supplies (``academy.supplied``), else drawn from the synced program like the
public overview -- behind a signed link that expires after a week.  Without a
valid token it is a 404, after expiry a 410.
"""

from __future__ import annotations

import json
from typing import Any

from django.conf import settings
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST, require_safe

from content import catalogue

from . import documents, pageviews, signups, supplied
from .presentation import ACADEMY_ROOT

NOINDEX = "noindex, nofollow"


def _private(response: HttpResponse) -> HttpResponse:
    response["Cache-Control"] = "private, no-store"
    response["X-Robots-Tag"] = NOINDEX
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _reply(status: int, body: dict[str, Any]) -> HttpResponse:
    return _private(JsonResponse(body, status=status))


def _same_origin(request: HttpRequest) -> bool:
    origin = request.headers.get("Origin", "")
    if not origin:
        return False
    return origin == f"{request.scheme}://{request.get_host()}" or origin in getattr(
        settings, "CSRF_TRUSTED_ORIGINS", ()
    )


def _body(request: HttpRequest) -> dict[str, Any] | None:
    if request.content_type != "application/json":
        return None
    raw = request.body
    if len(raw) > signups.MAX_BODY_BYTES:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _checked(request: HttpRequest) -> dict[str, Any] | HttpResponse:
    if not _same_origin(request):
        return _reply(403, {"ok": False, "error": "forbidden_origin"})
    data = _body(request)
    if data is None:
        return _reply(400, {"ok": False, "error": "invalid_body"})
    return data


@csrf_exempt
@require_POST
def signup(request: HttpRequest) -> HttpResponse:
    data = _checked(request)
    if isinstance(data, HttpResponse):
        return data
    try:
        signups.submit(data)
    except signups.SignupRefused as refusal:
        return _reply(400, {"ok": False, "error": str(refusal)})
    return _reply(200, {"ok": True})


@csrf_exempt
@require_POST
def pageview(request: HttpRequest) -> HttpResponse:
    """Count one Academy page view (cookieless daily counter; see ``academy.pageviews``)."""
    data = _checked(request)
    if isinstance(data, HttpResponse):
        return data
    outcome = pageviews.record(data, request.headers.get("User-Agent", ""))
    if outcome == "invalid_page":
        return _reply(400, {"ok": False, "error": "invalid_page"})
    return _private(HttpResponse(status=204))


@csrf_exempt
@require_POST
def confirm(request: HttpRequest) -> HttpResponse:
    data = _checked(request)
    if isinstance(data, HttpResponse):
        return data
    outcome = signups.confirm(data.get("token"))
    body = {"ok": outcome.ok, "state": outcome.state, "kind": outcome.kind}
    if outcome.kind == "recording":
        # The confirmation page sends the reader back where the request came from.
        body["back"] = f"{ACADEMY_ROOT}sessions/"
    elif outcome.program:
        body["back"] = f"{ACADEMY_ROOT}{outcome.program}/"
    return _reply(200 if outcome.ok else 400, body)


@require_safe
def syllabus(request: HttpRequest, name: str) -> HttpResponse:
    found = signups.syllabus_file_of(name, request.GET.get("token"))
    if found == "expired":
        return _private(HttpResponse("This link has expired.", status=410))
    if not isinstance(found, tuple):
        raise Http404
    program, lang = found
    record = catalogue.academy_page(f"{ACADEMY_ROOT}{program}/")
    shared = catalogue.academy_shared()
    if record is None or not shared:
        raise Http404
    # A finished file from the content repository, when it carries one.
    body = supplied.pdf(program, supplied.SYLLABUS, lang) or documents.syllabus(
        record, shared["data"], lang
    )
    response = HttpResponse(body, content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="{program}-syllabus-{lang}.pdf"'
    return _private(response)
