"""``/resources``, ``/resources/<slug>`` and the gated file (intakes 97facc21, a4b29400).

The catalogue lived at ``/downloads`` until intake a4b29400: a GET of the old
index or of an old resource page is a permanent redirect that keeps its query
(campaign attribution), while a POST to an old resource page (a form rendered
before the move) and an old file link still work in place.

The index and the resource page are public and cacheable: the form carries no
CSRF token, like the course page's registration form, because a submission
acts on no session and only stores a pending row and emails the typed address
(``accounts.services.downloads_catalog``).  The POST reply and the file are
``private, no-store``.  Every route 404s while ``DOWNLOADS_CATALOG_ENABLED``
is off.
"""

from __future__ import annotations

from django.conf import settings
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.utils.cache import add_never_cache_headers
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_safe

from accounts.services import downloads_catalog
from core.schema_ids import SITE_ORIGIN

RATE_LIMITED = "Too many attempts. Wait a minute and try again."


def _enabled() -> None:
    if not getattr(settings, "DOWNLOADS_CATALOG_ENABLED", False):
        raise Http404


def _revalidate(response: HttpResponse) -> HttpResponse:
    # The origin stores these anonymous pages and invalidates on a committed
    # metadata edit. Browser and edge copies must revalidate with the origin.
    response["Cache-Control"] = "public, max-age=0, s-maxage=0, must-revalidate"
    return response


def _private(response: HttpResponse) -> HttpResponse:
    add_never_cache_headers(response)
    response["Cache-Control"] = "private, no-store, max-age=0"
    return response


@require_safe
def downloads_index(request: HttpRequest) -> HttpResponse:
    _enabled()
    categories = downloads_catalog.categories()
    response = render(
        request,
        "account/downloads/index.html",
        {
            "categories": categories,
            # One goal per page: no "learn more about the community" band
            # under the catalogue or a resource (as on the course pages).
            "hide_tour_cta": True,
            "canonical_url": f"{SITE_ORIGIN}/resources",
            "seo_title": "Free Resources for Data and AI Engineers",
            "seo_description": "Download a worksheet for data engineering, machine learning or AI.",
        },
    )
    return _revalidate(response)


def _detail_context(item, form, offer) -> dict:
    from core.countries import ordered_countries

    return {
        # The country field's combobox options, as on the course page.
        "country_options": ordered_countries(),
        "resource": item,
        "hide_tour_cta": True,
        "form": form,
        "offer": offer,
        "contact_fields": downloads_catalog.visible_fields(form),
        "canonical_url": f"{SITE_ORIGIN}{item.path}",
        "seo_title": item.title if item.has_custom_target else f"{item.title}: Free PDF",
        "seo_description": item.page_lead,
    }


@require_safe
def legacy_downloads_index(request: HttpRequest) -> HttpResponse:
    """``/downloads``: the catalogue moved to ``/resources``."""

    _enabled()
    from content.public_views import permanent_public_redirect

    return permanent_public_redirect(request, target="/resources")


@csrf_exempt
@require_http_methods(["GET", "HEAD", "POST"])
def legacy_download_detail(request: HttpRequest, slug: str) -> HttpResponse:
    """``/downloads/<slug>``: a GET moves to ``/resources/<slug>``; a POST still submits.

    A page rendered before the move posts its form here, so the POST is
    answered in place, exactly as on the new address.
    """

    _enabled()
    if request.method == "POST":
        return download_detail(request, slug)
    from content.public_views import permanent_public_redirect

    return permanent_public_redirect(request, target=f"/resources/{slug}")


@csrf_exempt
@require_http_methods(["GET", "HEAD", "POST"])
def download_detail(request: HttpRequest, slug: str) -> HttpResponse:
    _enabled()
    item = downloads_catalog.resource(slug)
    if item is None:
        raise Http404
    offer = downloads_catalog.next_cohort_offer(item)
    if request.method != "POST":
        form = downloads_catalog.download_form(item, offer=offer)
        context = _detail_context(item, form, offer)
        return _revalidate(render(request, "account/downloads/detail.html", context))
    if str(request.POST.get("company") or "").strip():
        # The honeypot: nothing stored, no file; the blank form again.
        form = downloads_catalog.download_form(item, offer=offer)
        context = _detail_context(item, form, offer)
        return _private(render(request, "account/downloads/detail.html", context, status=400))
    form = downloads_catalog.download_form(item, request.POST, offer=offer)
    if not form.is_valid():
        context = _detail_context(item, form, offer)
        return _private(render(request, "account/downloads/detail.html", context, status=400))
    try:
        outcome = downloads_catalog.submit(item, form, offer=offer, viewer=request.user)
    except downloads_catalog.SubmitRefused:
        context = {**_detail_context(item, form, offer), "form_error": RATE_LIMITED}
        return _private(render(request, "account/downloads/detail.html", context, status=429))
    context = {
        "resource": item,
        "hide_tour_cta": True,
        "offer": offer,
        "outcome": outcome,
        "file_token": outcome.file_token,
    }
    return _private(render(request, "account/downloads/ready.html", context))


@require_safe
def download_file(request: HttpRequest, slug: str) -> HttpResponse:
    """The configured resource behind a fresh token; 404 otherwise.

    Tokens are minted only on a proof (an emailed link's click, or the
    signed-in owner of a confirmed address, intake 223bd9d8); the address
    must still be confirmed.
    """

    _enabled()
    token = request.GET.get("token")
    token_slug, address_id = downloads_catalog.file_token_payload(token)
    if token_slug != slug:
        raise Http404
    from content import catalogue, download_documents

    record = catalogue.download_worksheet(slug)
    if record is None:
        raise Http404
    if not downloads_catalog.address_confirmed(address_id):
        raise Http404
    from content.resource_page_settings import download_target

    target = download_target(slug)
    if target:
        response: HttpResponse = HttpResponseRedirect(target)
    else:
        response = HttpResponse(
            download_documents.worksheet(record), content_type="application/pdf"
        )
        response["Content-Disposition"] = f'attachment; filename="{slug}.pdf"'
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Robots-Tag"] = "noindex"
    response["Referrer-Policy"] = "no-referrer"
    return _private(response)
