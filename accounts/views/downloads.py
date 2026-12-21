"""``/resources``, ``/resources/<slug>`` and the gated file (intakes 97facc21, a4b29400).

The index and the anonymous resource page are public and cacheable: the
signed-out email form carries no CSRF token, like the course page's
registration form, because a submission acts on no session and only stores a
pending row and emails the typed address (``accounts.services.downloads_catalog``).
Authenticated GETs, every POST reply and the file are ``private, no-store``.
Every route 404s while ``DOWNLOADS_CATALOG_ENABLED`` is off.
"""

from __future__ import annotations

import logging
from typing import Any

from django.conf import settings
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.cache import add_never_cache_headers
from django.utils.http import urlencode
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_safe

from accounts.models import RegistrationResourceCount
from accounts.services import downloads_catalog, registration_resource
from core.schema_ids import SITE_ORIGIN

logger = logging.getLogger(__name__)

RATE_LIMITED = "Too many attempts. Wait a minute and try again."
PREPARE_FAILED = (
    "We couldn't prepare this PDF, but your request is saved. Try again in a few minutes."
)
REQUEST_FAILED = (
    "The request didn't go through, so nothing was saved. Check your connection and try again."
)
PUBLIC_SHORT_CACHE_CONTROL = "public, max-age=300, s-maxage=300"


def _enabled() -> None:
    if not getattr(settings, "DOWNLOADS_CATALOG_ENABLED", False):
        raise Http404


def _revalidate(response: HttpResponse) -> HttpResponse:
    # Browser copies revalidate with the edge/origin; ApexCutoverMiddleware
    # strips must-revalidate and adds s-maxage + stale-while-revalidate for
    # anonymous public requests on datatalks.club.
    response["Cache-Control"] = "public, max-age=0, must-revalidate"
    return response


def _private(response: HttpResponse) -> HttpResponse:
    add_never_cache_headers(response)
    response["Cache-Control"] = "private, no-store, max-age=0"
    return response


def _wants_json(request: HttpRequest) -> bool:
    accept = request.headers.get("Accept", "")
    return (
        "application/json" in accept or request.headers.get("X-Requested-With") == "XMLHttpRequest"
    )


def _has_social_providers() -> bool:
    from accounts.views.login import get_available_providers

    try:
        return bool(get_available_providers())
    except Exception:
        return False


def _login_url_for(item: downloads_catalog.Resource) -> str:
    next_path = f"{item.path}?get=1#get-pdf"
    return f"{reverse('account_login')}?{urlencode({'next': next_path})}"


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


@require_GET
def download_providers_fragment(request: HttpRequest, slug: str) -> HttpResponse:
    """Google/GitHub/Slack buttons for ``/resources/<slug>``, without a CSRF cookie."""

    from accounts.views.login import get_available_providers

    _enabled()
    item = downloads_catalog.resource(slug)
    if item is None:
        raise Http404
    next_path = f"{item.path}?get=1#get-pdf"
    try:
        providers = list(get_available_providers(next_path))
    except Exception:
        providers = []
    response = render(
        request,
        "courses/_registration_providers.html",
        {"registration_providers": providers},
    )
    response["Cache-Control"] = PUBLIC_SHORT_CACHE_CONTROL if providers else "private, no-store"
    return response


def _detail_context(
    item: downloads_catalog.Resource,
    *,
    form: Any,
    offer: downloads_catalog.CohortOffer | None,
    card_state: str,
    viewer: Any = None,
    previous_download: Any = None,
    already_registered: bool = False,
    missing_prompt: str = "",
    email_fold_open: bool = False,
    outcome: downloads_catalog.Outcome | None = None,
    auto_download: bool = False,
    form_error: str = "",
    card_error: str = "",
    card_error_saved: bool = False,
    submitted_email: str = "",
) -> dict[str, Any]:
    from core.countries import ordered_countries

    is_authenticated = bool(viewer is not None and getattr(viewer, "is_authenticated", False))
    viewer_email = str(getattr(viewer, "email", "") or "").strip() if is_authenticated else ""
    return {
        "country_options": ordered_countries(),
        "resource": item,
        "hide_tour_cta": True,
        "form": form,
        "offer": offer,
        "card_state": card_state,
        "is_signed_in": is_authenticated,
        "viewer_email": viewer_email,
        "previous_download": previous_download,
        "already_registered": already_registered,
        "missing_prompt": missing_prompt,
        "email_fold_open": email_fold_open,
        "outcome": outcome,
        "auto_download": auto_download,
        "form_error": form_error,
        "card_error": card_error,
        "card_error_saved": card_error_saved,
        "submitted_email": submitted_email,
        "download_has_providers": False if is_authenticated else _has_social_providers(),
        "download_login_url": "" if is_authenticated else _login_url_for(item),
        "contact_fields": downloads_catalog.visible_fields(form) if form is not None else [],
        "canonical_url": f"{SITE_ORIGIN}{item.path}",
        "seo_title": item.title if item.has_custom_target else f"{item.title}: Free PDF",
        "seo_description": item.page_lead,
    }


def _render_card_json(
    request: HttpRequest,
    context: dict[str, Any],
    *,
    status_name: str,
    http_status: int = 200,
    extra: dict[str, Any] | None = None,
) -> HttpResponse:
    html = render_to_string("account/downloads/_get.html", context, request=request)
    payload: dict[str, Any] = {"status": status_name, "html": html}
    if extra:
        payload.update(extra)
    return _private(JsonResponse(payload, status=http_status))


def _handle_signed_in(
    request: HttpRequest,
    item: downloads_catalog.Resource,
    offer: downloads_catalog.CohortOffer | None,
) -> HttpResponse:
    user = request.user
    previous_download = downloads_catalog.user_download(user, item.slug)
    already_registered = downloads_catalog.user_registered_for_offer(user, offer)
    missing = downloads_catalog.missing_profile_fields(user)
    missing_prompt = downloads_catalog.missing_profile_prompt(missing)

    if request.method != "POST":
        if request.GET.get("get") == "1" and not missing:
            try:
                outcome = downloads_catalog.submit_member(item, None, user=user, offer=offer)
            except Exception:
                logger.exception("download_member_auto_failed", extra={"slug": item.slug})
                form = downloads_catalog.member_download_form(
                    user,
                    item,
                    offer=offer,
                    previous_download=previous_download,
                    already_registered=already_registered,
                )
                context = _detail_context(
                    item,
                    form=form,
                    offer=offer,
                    card_state="error_failed",
                    viewer=user,
                    previous_download=previous_download,
                    already_registered=already_registered,
                    card_error=REQUEST_FAILED,
                )
                return _private(render(request, "account/downloads/detail.html", context))
            context = _detail_context(
                item,
                form=None,
                offer=offer,
                card_state="started",
                viewer=user,
                previous_download=previous_download,
                already_registered=already_registered or outcome.registration == "registered",
                outcome=outcome,
                auto_download=True,
            )
            return _private(render(request, "account/downloads/detail.html", context))

        form = downloads_catalog.member_download_form(
            user,
            item,
            offer=offer,
            previous_download=previous_download,
            already_registered=already_registered,
        )
        if previous_download is not None:
            card_state = "repeat"
        elif missing:
            card_state = "missing_profile"
        else:
            card_state = "signed_in"
        context = _detail_context(
            item,
            form=form,
            offer=offer,
            card_state=card_state,
            viewer=user,
            previous_download=previous_download,
            already_registered=already_registered,
            missing_prompt=missing_prompt,
        )
        return _private(render(request, "account/downloads/detail.html", context))

    form = downloads_catalog.member_download_form(
        user,
        item,
        request.POST,
        offer=offer,
        previous_download=previous_download,
        already_registered=already_registered,
    )
    if not form.is_valid():
        card_state = (
            "missing_profile" if missing else ("repeat" if previous_download else "signed_in")
        )
        context = _detail_context(
            item,
            form=form,
            offer=offer,
            card_state=card_state,
            viewer=user,
            previous_download=previous_download,
            already_registered=already_registered,
            missing_prompt=missing_prompt,
        )
        if _wants_json(request):
            return _render_card_json(request, context, status_name="invalid", http_status=400)
        return _private(render(request, "account/downloads/detail.html", context, status=400))

    try:
        outcome = downloads_catalog.submit_member(item, form, user=user, offer=offer)
    except Exception:
        logger.exception("download_member_submit_failed", extra={"slug": item.slug})
        context = _detail_context(
            item,
            form=form,
            offer=offer,
            card_state="error_failed",
            viewer=user,
            previous_download=previous_download,
            already_registered=already_registered,
            card_error=REQUEST_FAILED,
            card_error_saved=False,
        )
        if _wants_json(request):
            return _render_card_json(request, context, status_name="error_failed", http_status=500)
        return _private(render(request, "account/downloads/detail.html", context, status=500))

    # Verify the file target or PDF record is ready before telling the browser it started.
    if not item.has_custom_target:
        from content import catalogue

        if catalogue.download_worksheet(item.slug) is None:
            context = _detail_context(
                item,
                form=form,
                offer=offer,
                card_state="error_prepare",
                viewer=user,
                previous_download=previous_download,
                already_registered=already_registered or outcome.registration == "registered",
                card_error=PREPARE_FAILED,
                card_error_saved=True,
            )
            if _wants_json(request):
                return _render_card_json(
                    request, context, status_name="error_prepare", http_status=503
                )
            return _private(render(request, "account/downloads/detail.html", context, status=503))

    context = _detail_context(
        item,
        form=None,
        offer=offer,
        card_state="started",
        viewer=user,
        previous_download=previous_download,
        already_registered=already_registered or outcome.registration == "registered",
        outcome=outcome,
        auto_download=True,
    )
    if _wants_json(request):
        return _render_card_json(
            request,
            context,
            status_name="started",
            extra={
                "file_url": outcome.file_url,
                "is_pdf": not item.has_custom_target,
            },
        )
    return _private(render(request, "account/downloads/detail.html", context))


@csrf_exempt
@require_http_methods(["GET", "HEAD", "POST"])
def download_detail(request: HttpRequest, slug: str) -> HttpResponse:
    from core.db_router import replica_reads

    _enabled()
    # Catalogue + offer configuration never changes on this request: read it
    # from the standby even on POST, instead of paying primary round trips
    # before the first write.
    with replica_reads():
        item = downloads_catalog.resource(slug)
        if item is None:
            raise Http404
        # The anonymous card never renders the offer (no enroll checkbox, no
        # registration confirm): skip the campaign lookup entirely on that
        # path.  Prod 14 Dec 2026: the anon miss paid 3-4 replica statements
        # for an offer the template ignores.
        offer = downloads_catalog.next_cohort_offer(item) if request.user.is_authenticated else None

    if request.user.is_authenticated:
        return _handle_signed_in(request, item, offer)

    if request.method != "POST":
        form = downloads_catalog.signed_out_download_form()
        context = _detail_context(
            item,
            form=form,
            offer=offer,
            card_state="signed_out",
            email_fold_open=request.GET.get("email") == "1",
        )
        return _revalidate(render(request, "account/downloads/detail.html", context))

    if str(request.POST.get("company") or "").strip():
        # The honeypot: nothing stored, no file; the blank form again.
        form = downloads_catalog.signed_out_download_form()
        context = _detail_context(
            item,
            form=form,
            offer=offer,
            card_state="signed_out",
            email_fold_open=True,
        )
        return _private(render(request, "account/downloads/detail.html", context, status=400))

    form = downloads_catalog.signed_out_download_form(request.POST)
    if not form.is_valid():
        context = _detail_context(
            item,
            form=form,
            offer=offer,
            card_state="signed_out",
            email_fold_open=True,
        )
        if _wants_json(request):
            return _render_card_json(request, context, status_name="invalid", http_status=400)
        return _private(render(request, "account/downloads/detail.html", context, status=400))

    try:
        outcome = downloads_catalog.submit_signed_out(item, form)
    except downloads_catalog.SubmitRefused:
        context = _detail_context(
            item,
            form=form,
            offer=offer,
            card_state="signed_out",
            email_fold_open=True,
            form_error=RATE_LIMITED,
        )
        if _wants_json(request):
            return _render_card_json(request, context, status_name="rate_limited", http_status=429)
        return _private(render(request, "account/downloads/detail.html", context, status=429))

    context = _detail_context(
        item,
        form=None,
        offer=offer,
        card_state="check_inbox",
        outcome=outcome,
        submitted_email=outcome.email,
    )
    if _wants_json(request):
        return _render_card_json(request, context, status_name="check_inbox")
    return _private(render(request, "account/downloads/detail.html", context))


@require_safe
def download_file(request: HttpRequest, slug: str) -> HttpResponse:
    """The configured resource behind a fresh token; 404 otherwise.

    Tokens are minted on an emailed link's click (confirmed address) or for a
    signed-in member's own session.
    """

    _enabled()
    stage = request.GET.get("registration_offer")
    token = request.GET.get("token", "")
    if stage is not None:
        if (
            stage not in {"click", "file"}
            or slug != registration_resource.SLUG
            or not registration_resource.authorized(request, token, stage)
        ):
            raise Http404
        if stage == "click":
            if request.method != "GET":
                raise Http404
            registration_resource.count(request, RegistrationResourceCount.Metric.CLICK)
            response: HttpResponse = HttpResponseRedirect(
                registration_resource.url(request, "file")
            )
            response["Referrer-Policy"] = "no-referrer"
            return _private(response)
    elif not downloads_catalog.file_token_authorize(token, slug, user=request.user):
        raise Http404
    from content import catalogue, download_documents

    record = catalogue.download_worksheet(slug)
    if record is None:
        raise Http404
    from content.resource_page_settings import download_target

    target = download_target(slug)
    if target:
        if stage == "file":
            raise Http404
        response = HttpResponseRedirect(target)
    else:
        response = HttpResponse(
            download_documents.worksheet(record), content_type="application/pdf"
        )
        response["Content-Disposition"] = f'attachment; filename="{slug}.pdf"'
    if stage == "file":
        registration_resource.count(request, RegistrationResourceCount.Metric.DOWNLOAD)
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Robots-Tag"] = "noindex"
    response["Referrer-Policy"] = "no-referrer"
    return _private(response)
