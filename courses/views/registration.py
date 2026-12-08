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

from django.contrib.auth import login
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponsePermanentRedirect,
    JsonResponse,
)
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET

from core.countries import ordered_countries
from core.db_router import replica_reads
from core.ttl_cache import SharedTTLCache
from courses.course_page_content import registration_course_hero
from courses.models.cohort import CourseRegistration, RegistrationCampaign
from courses.models.homework import Homework
from courses.models.project import Project
from courses.registration import youtube_embed_url
from courses.services import cross_sell
from courses.services import registration_flow as flow
from courses.services.invite_links import remember_invite_visit
from courses.services.registration_campaigns import hosting_family
from courses.services.registration_counts import public_course_registration_count
from courses.views.course_page_context import cohort_materials_link
from courses.views.registration_marketing import (
    application_notice_in_copy,
    registration_marketing,
)
from courses.views.registration_panel import (
    FLASH_CONFIRMED,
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

    return (
        Homework.objects.filter(course=course).exists()
        or Project.objects.filter(course=course).exists()
    )


def _active_registration_campaign(campaign_slug: str) -> RegistrationCampaign:
    return get_object_or_404(
        RegistrationCampaign.objects.select_related("current_course", "current_course__course"),
        slug=campaign_slug,
        is_active=True,
    )


#: The POST's campaign row and the page hosting it, shared by every worker.
#: A warm member POST read them from the standby in five statements (campaign,
#: cohort scan, same-slug family, family editions, active campaigns) on every
#: submit; one cache read replaces them (intake 86f46b12).  A write to a
#: campaign, cohort or course replaces the generation at once, so a
#: deactivated campaign or a moved cohort is seen by the next POST.
_POST_CAMPAIGN_CACHE: SharedTTLCache[str, tuple[RegistrationCampaign, str]] = SharedTTLCache(
    "courses.registration_post_campaign",
    ttl_seconds=300.0,
    invalidated_by_labels=frozenset(
        {"courses.registrationcampaign", "courses.cohort", "courses.course"}
    ),
)


class _InactiveCampaign(Exception):
    """No active campaign has this slug: answer 404 and cache nothing."""


def _post_campaign_and_host_page(campaign_slug: str) -> tuple[RegistrationCampaign, str]:
    def compute() -> tuple[RegistrationCampaign, str]:
        # A miss reads from the local standby, never the WireGuard primary
        # (intake 488a5ac3).
        with replica_reads():
            campaign = (
                RegistrationCampaign.objects.select_related(
                    "current_course", "current_course__course"
                )
                .filter(slug=campaign_slug, is_active=True)
                .first()
            )
            if campaign is None:
                raise _InactiveCampaign
            return campaign, registration_page_path(campaign)

    try:
        return _POST_CAMPAIGN_CACHE.get_or_compute(campaign_slug, compute)
    except _InactiveCampaign:
        raise Http404("No active registration campaign.") from None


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

    campaign = _active_registration_campaign(campaign_slug)
    cross_sell.remember_click(request, campaign)
    remember_invite_visit(request, campaign)
    family = hosting_family(campaign)
    if family is not None:
        target = course_family_url(family)
        query = request.META.get("QUERY_STRING", "")
        if query:
            target = f"{target}?{query}"
        return HttpResponsePermanentRedirect(f"{target}#register")
    return render(request, "courses/register.html", _standalone_context(request, campaign))


def registration_providers_fragment_view(request: HttpRequest, campaign_slug: str) -> HttpResponse:
    """The new visitor's Google/GitHub/Slack buttons, without a CSRF cookie.

    allauth starts a provider sign-in with a CSRF-protected POST, so the
    buttons omit ``csrfmiddlewaretoken`` here and the page script fetches a
    token from ``registration_csrf_token_view`` only when the visitor clicks a
    provider button.  That keeps clean anonymous browsers free of a
    ``csrftoken`` cookie on every course-page load.
    """

    from accounts.views.login import get_available_providers

    campaign = _active_registration_campaign(campaign_slug)
    page_path = f"{registration_page_path(campaign)}#register"
    try:
        providers = list(get_available_providers(page_path))
    except Exception:  # A provider misconfiguration must not break the page.
        providers = []
    response = render(
        request,
        "courses/_registration_providers.html",
        {"registration_providers": providers},
    )
    response["Cache-Control"] = "private, no-store"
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
    if pending is None:
        return render(
            request,
            "courses/registration_pending_confirm.html",
            {**context, "outcome": "invalid"},
            status=404,
        )
    campaign = pending.campaign
    page_path = registration_page_path(campaign) if campaign.is_active else ""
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
    return redirect(f"{page_path}#register")
