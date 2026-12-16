"""``/courses/register/<campaign>/``: now a redirect, a POST target, and a fallback.

Registration lives on the course page ``/courses/<family>`` in its ``#register``
section (owner decision 2026-12-06).  This URL

* answers ``GET`` with a 301 to ``/courses/<family>?<same query>#register``
  when the campaign has a family page (``hosting_family``), after counting a
  cross-sell link click (``?src=``), so old links and emails keep working;
* is the action every registration form posts to
  (``courses.views.registration_panel.handle_registration_post``), which
  redirects back to the page the visitor came from;
* still renders the standalone campaign page for an active campaign with no
  family page.

``/courses/register/finish/<token>/`` is the new visitor's confirm page: one
explicit button, so a mail scanner that follows the link registers nobody.
"""

from __future__ import annotations

import json

from django.conf import settings
from django.contrib.auth import login
from django.db.models import Q, StringAgg, Subquery, TextField, Value
from django.db.models.functions import Cast, JSONObject
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponsePermanentRedirect,
    JsonResponse,
)
from django.middleware.csrf import get_token
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET

from core.cache_policy import PUBLIC_SHORT_CACHE_CONTROL
from core.countries import ordered_countries
from core.db_router import replica_reads
from core.ttl_cache import MonotonicTTLCache, SharedTTLCache
from courses.course_page_content import registration_course_hero
from courses.models.cohort import Cohort, CourseRegistration, RegistrationCampaign
from courses.models.homework import Homework
from courses.models.project import Project
from courses.registration import youtube_embed_url
from courses.services import cross_sell
from courses.services import registration_flow as flow
from courses.services.invite_links import remember_invite_visit
from courses.services.registration_campaigns import (
    campaign_slug_in_registration_url,
    family_registration,
    hosting_family,
)
from courses.services.registration_counts import public_course_registration_count
from courses.views.course_page_context import cohort_materials_link
from courses.views.registration_form import (
    NEXT_COHORT_DEFAULTS_ATTR,
    defaults_for_editions,
)
from courses.views.registration_marketing import (
    application_notice_in_copy,
    registration_marketing,
)
from courses.views.registration_panel import (
    FLASH_CONFIRMED,
    FLASH_COOKIE,
    handle_registration_post,
    registration_is_gated,
    registration_panel_context,
    remember_completed,
    set_flash,
)
from courses.views.url_utils import course_family_url

#: The old name of the form save, kept for its callers and tests (CMP bfe9924).
_save_registration_if_valid = flow.save_registration_form

__all__ = [
    "campaign_course_is_open",
    "registration_campaign_view",
    "registration_csrf_token_view",
    "registration_is_gated",
    "registration_page_path",
    "registration_pending_confirm_view",
    "registration_providers_fragment_view",
]


def campaign_course_starts_on(campaign: RegistrationCampaign):
    """The promoted cohort's start date while it is still ahead, else ``None``."""

    course = campaign.current_course
    if course is None or course.finished or course.start_date is None:
        return None
    if course.start_date <= timezone.localdate():
        return None
    return course.start_date


_COHORT_HAS_MATERIALS_CACHE: MonotonicTTLCache[tuple[object, ...], bool] = MonotonicTTLCache(
    ttl_seconds=60.0,
    invalidated_by_labels=frozenset({"courses.homework", "courses.project", "courses.cohort"}),
)


def _savepoint_scope() -> tuple[str, ...]:
    from django.db import connection

    savepoints = getattr(connection, "savepoint_ids", None)
    return tuple(savepoints) if savepoints else ()


def campaign_course_is_open(campaign: RegistrationCampaign) -> bool:
    """Whether the promoted cohort is running now, so a visitor can start today.

    A cohort that has not started yet is not open, even when its homework is
    already published (a new edition is set up ahead of its start): the page
    then registers for an upcoming cohort and offers the materials as a
    secondary way in.
    """

    course = campaign.current_course
    if course is None or campaign_course_starts_on(campaign) is not None:
        return False

    return _COHORT_HAS_MATERIALS_CACHE.get_or_compute(
        (course.pk, _savepoint_scope()),
        lambda: (
            Homework.objects.filter(course=course).exists()
            or Project.objects.filter(course=course).exists()
        ),
    )


#: The POST's campaign row and the page hosting it, shared by every worker.
#: A warm member POST read them from the standby in five statements (campaign,
#: cohort scan, same-slug family, family editions, active campaigns) on every
#: submit; one cache read replaces them (intake 86f46b12).  A write to a
#: campaign, cohort or course replaces the generation at once, so a
#: deactivated campaign or a moved cohort is seen by the next POST.
#: The row also carries its form's "next cohort" defaults (six family reads
#: per form for a campaign promoting no cohort otherwise), and the standalone
#: GET renders from it instead of reading the campaign again.
_POST_CAMPAIGN_CACHE: SharedTTLCache[str, tuple[RegistrationCampaign, str]] = SharedTTLCache(
    "courses.registration_post_campaign",
    ttl_seconds=300.0,
    invalidated_by_labels=frozenset(
        {"courses.registrationcampaign", "courses.cohort", "courses.course"}
    ),
)


class _InactiveCampaign(Exception):
    """No active campaign has this slug: answer 404 and cache nothing."""


def _prepare_campaign_page(campaign: RegistrationCampaign, bindings: list[dict]) -> str:
    """Resolve the form defaults and host together, without per-family reads.

    The default family may be hidden. Only a visible family offering this
    campaign can host it. A same-slug family with no editions has exactly the
    same defaults and standalone path as a missing family.
    """
    slug = campaign.slug
    bound = Cohort.objects.filter(registration_url__contains=f"/register/{slug}")
    candidates = Q(course_id__in=bound.values("course_id")) | Q(course__slug=slug)
    promoted = campaign.current_course
    if promoted:
        candidates |= Q(course_id=promoted.course_id)
    rows = list(
        Cohort.objects.filter(candidates)
        .select_related("course")
        .only(
            "course__slug",
            "course__visible",
            "year",
            "registration_url",
            "visible",
            "delivery_mode",
            "finished",
        )
        .order_by("id")
    )
    families = {}
    if promoted:
        families[promoted.course_id] = promoted.course
    for row in rows:
        if campaign_slug_in_registration_url(row.registration_url) == slug:
            families[row.course_id] = row.course
    for row in rows:
        if row.course.slug == slug:
            families[row.course_id] = row.course
    defaults = None
    if not promoted:
        family_id = next(iter(families), None)
        editions = sorted(
            (row for row in rows if row.visible and row.course_id == family_id),
            key=lambda row: (row.year, row.pk),
            reverse=True,
        )
        defaults = defaults_for_editions([(row.delivery_mode, row.finished) for row in editions])
    setattr(campaign, NEXT_COHORT_DEFAULTS_ATTR, defaults)
    if getattr(settings, "REGISTRATION_ON_COURSE_PAGE", True):
        offers = [RegistrationCampaign(**binding) for binding in bindings]
        for family in families.values():
            if family.visible:
                editions = [row for row in rows if row.visible and row.course_id == family.pk]
                selected = family_registration(family, editions=editions, campaigns=offers).campaign
                if selected and selected.pk == campaign.pk:
                    return course_family_url(family)
    return reverse("registration_campaign", args=[slug])


def _post_campaign_and_host_page(campaign_slug: str) -> tuple[RegistrationCampaign, str]:
    def compute() -> tuple[RegistrationCampaign, str]:
        # A miss reads from the local standby, never the WireGuard primary
        # (intake 488a5ac3).
        with replica_reads():
            # Project all active bindings as one scalar, without fetching
            # the other campaigns' page content. StringAgg works on both
            # SQLite and PostgreSQL. Sort after decoding for a stable tie.
            binding = JSONObject(id="id", slug="slug", current_course_id="current_course_id")
            bindings = (
                RegistrationCampaign.objects.filter(is_active=True)
                .order_by()
                .values("is_active")
                .annotate(rows=StringAgg(Cast(binding, TextField()), Value(",")))
                .values("rows")
            )
            campaign = (
                RegistrationCampaign.objects.select_related(
                    "current_course", "current_course__course"
                )
                .filter(slug=campaign_slug, is_active=True)
                .annotate(_bindings=Subquery(bindings))
                .first()
            )
            if campaign is None:
                raise _InactiveCampaign
            data = json.loads(f"[{campaign._bindings}]")
            del campaign._bindings
            data.sort(key=lambda binding: binding["id"])
            return campaign, _prepare_campaign_page(campaign, data)

    try:
        return _POST_CAMPAIGN_CACHE.get_or_compute(campaign_slug, compute)
    except _InactiveCampaign:
        raise Http404("No active registration campaign.") from None


def _host_page_path(campaign: RegistrationCampaign) -> str:
    """The active campaign's hosting page from the shared cache, else ``""``.

    Five family reads per finish click and providers fetch otherwise (intake
    59a84e14); a deactivation or a moved cohort replaces the cache at once.
    """

    if not campaign.is_active:
        return ""
    try:
        return _post_campaign_and_host_page(campaign.slug)[1]
    except Http404:
        return ""


def registration_page_path(campaign: RegistrationCampaign) -> str:
    """The page whose ``#register`` section hosts this campaign."""

    family = hosting_family(campaign)
    if family is not None:
        return course_family_url(family)
    return reverse("registration_campaign", args=[campaign.slug])


def _standalone_context(request: HttpRequest, campaign: RegistrationCampaign) -> dict:
    public_count = public_course_registration_count(campaign)
    panel = registration_panel_context(request, campaign, page_path=request.path)
    start_course_url = panel["registration_start_course_url"]
    signup_count = public_count.count if public_count is not None else None
    # On an application campaign the "already open, start now" box would
    # contradict "acceptance is not automatic": it shows only once the
    # visitor's application is approved (CMP 159e8a4).
    course_is_open = campaign_course_is_open(campaign) and (
        not cross_sell.needs_application(campaign)
        or (
            panel["registration"] is not None
            and panel["registration"].status == CourseRegistration.Status.APPROVED
        )
    )
    course_starts_on = campaign_course_starts_on(campaign)
    materials_url = ""
    if course_starts_on is not None:
        materials_url, _ = cohort_materials_link(campaign.current_course)
    return {
        **panel,
        "course": campaign.current_course,
        "course_is_open": course_is_open,
        "course_starts_on": course_starts_on,
        "materials_url": materials_url,
        "signup_count": signup_count,
        "course_hero": registration_course_hero(
            campaign,
            signup_count=signup_count,
            has_course=campaign.current_course is not None,
            course_is_open=course_is_open,
            start_course_url=start_course_url,
            course_starts_on=course_starts_on,
            materials_url=materials_url,
        ),
        "marketing": registration_marketing(campaign.marketing_markdown, title=campaign.title),
        "application_notice_in_copy": application_notice_in_copy(
            campaign.application_notice, campaign.marketing_markdown
        ),
        "video_embed_url": youtube_embed_url(campaign.video_url),
        "start_course_url": start_course_url,
        "country_options": ordered_countries(),
    }


@csrf_exempt
def registration_campaign_view(request: HttpRequest, campaign_slug: str) -> HttpResponse:
    """GET: 301 to the course page (or the standalone page); POST: the section's form.

    CSRF is checked inside ``handle_registration_post`` for every POST except
    the new visitor's submit, which only keeps a pending row and emails the
    typed address (see ``courses.views.registration_panel``).
    """

    if request.method == "POST":
        # Campaign and family configuration come from the shared cache (a
        # miss reads the local standby): the POST's own reads of the viewer's
        # registration and profile stay on the primary (intakes 488a5ac3,
        # 86f46b12).
        campaign, host_page = _post_campaign_and_host_page(campaign_slug)
        page_path = request.POST.get("page") or ""
        if page_path not in {host_page, request.path}:
            page_path = host_page
        response = handle_registration_post(request, campaign, page_path=page_path)
        if (
            not request.user.is_authenticated
            and not registration_is_gated(request)
            and response.status_code == 302
        ):
            # The revert lever's old anonymous form answers in place, as it
            # always did: the panel reads the outcome the POST left in the
            # session (the saved registration, or the form with its errors).
            return render(request, "courses/register.html", _standalone_context(request, campaign))
        return response

    # The 301 target comes from the shared campaign cache (four standby reads
    # otherwise, intake 59a84e14); the standalone page renders the same
    # cached row instead of reading the campaign again.
    campaign, host_page = _post_campaign_and_host_page(campaign_slug)
    redirect_response = _host_page_redirect(request, campaign, host_page)
    if redirect_response is not None:
        return redirect_response
    cross_sell.remember_click(request, campaign)
    remember_invite_visit(request, campaign)
    response = render(request, "courses/register.html", _standalone_context(request, campaign))
    if request.COOKIES.get(FLASH_COOKIE, "").startswith(f"{campaign.pk}:"):
        response.delete_cookie(FLASH_COOKIE, path="/")
    return response


def _family_page_redirect(request: HttpRequest, campaign_slug: str) -> HttpResponse | None:
    """Count the ``?src`` click, keep the ``?ref`` visit, 301 to the course page.

    ``None`` when the campaign has no family page (it keeps its standalone
    page).  Raises ``Http404`` for an unknown or inactive campaign.
    """

    campaign, host_page = _post_campaign_and_host_page(campaign_slug)
    return _host_page_redirect(request, campaign, host_page)


def _host_page_redirect(
    request: HttpRequest, campaign: RegistrationCampaign, host_page: str
) -> HttpResponse | None:
    """The 301 to the hosting course page, ``None`` for a standalone campaign."""

    if host_page == reverse("registration_campaign", args=[campaign.slug]):
        return None
    cross_sell.remember_click(request, campaign)
    remember_invite_visit(request, campaign)
    query = request.META.get("QUERY_STRING", "")
    target = f"{host_page}?{query}" if query else host_page
    return HttpResponsePermanentRedirect(f"{target}#register")


def legacy_registration_redirect(request: HttpRequest, campaign_slug: str) -> HttpResponse | None:
    """The old ``/register/<campaign>`` links: one hop to the course page.

    They used to 301 to ``/courses/register/<campaign>/``, which 301s again
    to the course page.  The tracking that second hop did (``?src`` click,
    ``?ref`` invite visit) runs here instead, on this site's session.  ``None``
    tells the caller to keep its old redirect: an unsafe method, a
    credential-shaped query (refused there), the retired courses host (its
    session would not reach this site), or a campaign without a family page
    or not active.
    """

    from core.sensitive_query import has_sensitive_query_key
    from courses.views.course_aliases import _on_the_legacy_courses_host

    if (
        request.method not in {"GET", "HEAD"}
        or has_sensitive_query_key(request)
        or _on_the_legacy_courses_host(request)
    ):
        return None
    try:
        response = _family_page_redirect(request, campaign_slug)
    except Http404:
        return None
    if response is None:
        return None
    # A tracked link writes this visitor's session: never shared.  A clean
    # link is the same redirect for everybody, cached like the alias was.
    response["Cache-Control"] = (
        "private, no-store" if request.META.get("QUERY_STRING") else PUBLIC_SHORT_CACHE_CONTROL
    )
    return response


def legacy_registration_view(request: HttpRequest, campaign_slug: str) -> HttpResponse:
    """``/register/<campaign>`` (no slash): one hop, else the old alias redirect."""

    from content.public_views import permanent_public_redirect

    response = legacy_registration_redirect(request, campaign_slug)
    if response is not None:
        return response
    return permanent_public_redirect(
        request, target=reverse("registration_campaign", args=[campaign_slug])
    )


def registration_providers_fragment_view(request: HttpRequest, campaign_slug: str) -> HttpResponse:
    """The new visitor's Google/GitHub/Slack buttons, without a CSRF cookie.

    allauth starts a provider sign-in with a CSRF-protected POST, so the
    buttons omit ``csrfmiddlewaretoken`` here and the page script fetches a
    token from ``registration_csrf_token_view`` only when the visitor clicks a
    provider button.  That keeps clean anonymous browsers free of a
    ``csrftoken`` cookie on every course-page load.
    """

    from accounts.views.login import get_available_providers

    # The campaign and its hosting page from the shared cache (four standby
    # reads per fetch otherwise, intake 59a84e14).
    _campaign, host_page = _post_campaign_and_host_page(campaign_slug)
    page_path = f"{host_page}#register"
    try:
        providers = list(get_available_providers(page_path))
    except Exception:  # A provider misconfiguration must not break the page.
        providers = []
    # The body depends only on the campaign: the provider list and the
    # ``next`` back to its page, no CSRF token, no viewer state.  Clean
    # anonymous fetches share it (page cache and edge, five minutes; the
    # registry class is ``PUBLIC_CATALOG_DETAIL``); the response policy keeps
    # a signed-in or cookie-bearing fetch private.  An empty list is the
    # misconfiguration state and is never shared, so the fix shows at once.
    response = render(
        request,
        "courses/_registration_providers.html",
        {"registration_providers": providers},
    )
    response["Cache-Control"] = PUBLIC_SHORT_CACHE_CONTROL if providers else "private, no-store"
    return response


@require_GET
def registration_csrf_token_view(request: HttpRequest) -> HttpResponse:
    """Mint a CSRF token lazily when a visitor submits a provider sign-in."""

    response = JsonResponse({"csrfToken": get_token(request)})
    response["Cache-Control"] = "private, no-store"
    return response


def registration_pending_confirm_view(request: HttpRequest, token: str) -> HttpResponse:
    """A new visitor's emailed link: one button completes the registration.

    GET only shows the page (mail scanners follow links); POST creates the
    account when the address has none (and signs it in on this device),
    records the registration or application, and returns to the course page.
    An address that already has an account gets the registration on that
    account but is never signed in by the link.
    """

    pending = flow.pending_for_token(token)
    context = {"pending": pending, "token": token}
    if pending is not None and pending.completed_at is not None:
        # A download's cohort link (intake 223bd9d8): the click on this
        # emailed token is the proof that hands over the file, including a
        # replay and a row another of our links already completed.
        # The emailed token lasts as long as the row's ``expires_at``; a
        # replay after that mints no fresh file link.
        slug = _pending_download_slug(pending)
        if slug and pending.expires_at <= timezone.now():
            context.update(
                campaign=pending.campaign,
                download_page=reverse("download_detail", args=[slug]),
            )
            return render(
                request,
                "courses/registration_pending_confirm.html",
                {**context, "outcome": "expired"},
                status=410,
            )
        download_context = _pending_download_context(pending)
        if download_context:
            context.update(campaign=pending.campaign, **download_context)
            return render(
                request,
                "courses/registration_pending_confirm.html",
                {**context, "outcome": "done"},
            )
    if pending is None:
        return render(
            request,
            "courses/registration_pending_confirm.html",
            {**context, "outcome": "invalid"},
            status=404,
        )
    campaign = pending.campaign
    page_path = _host_page_path(campaign)
    context.update(
        campaign=campaign,
        page_path=page_path,
        requires_approval=flow.campaign_requires_approval(campaign),
        cohort=campaign.current_course,
    )
    if pending.completed_at is not None:
        if page_path:
            return redirect(f"{page_path}#register")
        return render(
            request, "courses/registration_pending_confirm.html", {**context, "outcome": "done"}
        )
    if not flow.pending_is_usable(pending):
        slug = _pending_download_slug(pending)
        if slug:
            context["download_page"] = reverse("download_detail", args=[slug])
        return render(
            request,
            "courses/registration_pending_confirm.html",
            {**context, "outcome": "expired"},
            status=410,
        )
    if request.method != "POST":
        return render(
            request, "courses/registration_pending_confirm.html", {**context, "outcome": "ready"}
        )

    completion = flow.complete_pending_registration(pending)
    if completion.created_account and not request.user.is_authenticated:
        login(request, completion.user, backend="accounts.backends.DurableAccountBackend")
    set_flash(request, campaign, FLASH_CONFIRMED)
    remember_completed(request, campaign, completion.registration)
    download_context = _pending_download_context(pending)
    if download_context:
        context.update(download_context)
        return render(
            request,
            "courses/registration_pending_confirm.html",
            {**context, "outcome": "confirmed"},
        )
    return redirect(f"{page_path}#register")


def _pending_download_slug(pending) -> str:
    return str((pending.payload or {}).get(flow.DOWNLOAD_PAYLOAD_KEY) or "")


def _pending_download_context(pending) -> dict[str, str | bool]:
    from accounts.services import downloads_catalog
    from content.resource_page_settings import download_target

    slug = _pending_download_slug(pending)
    url = downloads_catalog.file_url_for_proven_email(slug, pending.email_normalized)
    if not url:
        return {}
    return {"download_url": url, "custom_resource_target": bool(download_target(slug))}
