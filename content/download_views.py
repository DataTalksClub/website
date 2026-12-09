"""``/downloads/<slug>.pdf``: a printable worksheet, drawn from its synced record."""

from __future__ import annotations

import hashlib

from django.conf import settings
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseRedirect
from django.views.decorators.http import require_safe

from core.cache_policy import PUBLIC_SHORT_CACHE_CONTROL
from core.schema_ids import SITE_ORIGIN

from . import catalogue, download_documents

#: The drawn PDFs, by slug, with the checksum of the record each was drawn from.
_DRAWN: dict[str, tuple[str, bytes]] = {}
DRAWN_CACHE_SIZE = 16


@require_safe
def worksheet_pdf(request: HttpRequest, slug: str) -> HttpResponse:
    """The worksheet as a PDF download, or 404 while no synced row publishes it."""

    record = catalogue.download_worksheet(slug)
    if record is None:
        raise Http404
    if getattr(settings, "DOWNLOADS_GATE_LEGACY_PDF", False):
        # The gated catalogue owns the file now: send old links to the
        # resource page, never cached (invalidate /downloads/* at the CDN
        # when switching this on; _docs/design/specs/downloads-catalog.md).
        redirect = HttpResponseRedirect(f"/downloads/{slug}")
        redirect["Cache-Control"] = "private, no-store, max-age=0"
        return redirect
    checksum = str((record.get("provenance") or {}).get("checksum") or "")
    held = _DRAWN.get(slug)
    if held is None or held[0] != checksum or not checksum:
        held = (checksum, download_documents.worksheet(record))
        if len(_DRAWN) >= DRAWN_CACHE_SIZE:
            _DRAWN.clear()
        _DRAWN[slug] = held
    body = held[1]
    response = HttpResponse(body, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{slug}.pdf"'
    response["Cache-Control"] = PUBLIC_SHORT_CACHE_CONTROL
    response["ETag"] = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    response["X-Content-Type-Options"] = "nosniff"
    # A PDF has no <head>, so its canonical address travels in a Link header.
    response["Link"] = f'<{SITE_ORIGIN}{record["public_path"]}>; rel="canonical"'
    return response
