import dataclasses

from django.conf import settings
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import render
from django.urls import reverse

from content.social_images.subjects import course_card_from_course, og_image_url
from core.robots import mark_cohort_page
from courses.services.invite_links import (
    INVITE_QUERY_PARAM,
    family_campaign,
    remember_invite_visit,
)
from courses.views.course_page_context import (
    cohort_public_or_none,
    course_family_page_context,
    course_family_page_data,
    course_page_context,
    course_page_data,
)


def course_view(
    request: HttpRequest,
    course_slug: str,
    cohort_identifier: str | int | None = None,
) -> HttpResponse:
    """The one entry point for both course-family shapes.

    The two-segment shape (``<family>/<cohort_identifier>``, name
    ``cohort``) is ambiguous on its face -- the second segment could name a
    cohort or a shared-curriculum module -- so it dispatches: a shared
    module slug renders the cohort-free shared page, and a cohort identifier
    renders the cohort page directly, since this bare path is already the
    canonical one (issue #320). The one-segment legacy edition-slug shim
    (name ``course``) calls this with no identifier and always renders the
    cohort page.
    """

    public = None
    if cohort_identifier is not None:
        from .shared_course import dispatch_two_segment_path

        # A module slug never equals a cohort identifier of the same family,
        # so the cohort's own shared value answers first: a cohort page then
        # costs one shared value instead of two (intake 2a615bbd).
        public = cohort_public_or_none(course_slug, cohort_identifier)
        if public is None:
            dispatched = dispatch_two_segment_path(request, course_slug, str(cohort_identifier))
            if dispatched is not None:
                return dispatched

    return _render_cohort_page(request, course_slug, cohort_identifier, public)


def cohort_series_path(cohort) -> str:
    """The public path of the cohort's course event series, or ``""``.

    The authoritative binding is ``CohortSignupEvents.event_series`` (written by
    cohort assignment and the backfill). Only a series whose public page
    answers is linked: active, publicly listed, with a published event.
    """

    from community_base.events.models import Event

    from event_registrants.models import CohortSignupEvents
    from events.lifecycle import PUBLISHED_STATUSES

    slug = (
        CohortSignupEvents.objects.filter(
            cohort=cohort,
            event_series__is_active=True,
            event_series__visibility="public",
        )
        .values_list("event_series__slug", "event_series_id")
        .first()
    )
    if slug is None or not slug[0]:
        return ""
    if not Event.objects.filter(event_series_id=slug[1], status__in=PUBLISHED_STATUSES).exists():
        return ""
    return f"/events/series/{slug[0]}"


def _render_cohort_page(
    request: HttpRequest,
    course_slug: str,
    cohort_identifier: str | int | None,
    public: dict | None = None,
) -> HttpResponse:
    from .shared_course import remember_path_cohort

    data = course_page_data(course_slug, request.user, cohort_identifier, public=public)
    # A signed-in learner on this cohort's page now views this cohort.
    remember_path_cohort(request, data.course.course.slug, data.course.identifier)
    # The canonical-URL context processor reads the routed cohort from here
    # instead of loading the same row again.
    request._resolved_cohort = data.course  # type: ignore[attr-defined]
    # Cohort pages stay noindex whatever their cache class (core.robots).
    mark_cohort_page(request)
    context = course_page_context(data)
    # A cohort page ends on one closing call: the Academy stripe the Courses
    # section carries, not that and the site-wide tour band in a row.
    context["hide_tour_cta"] = True
    context["cohort_events_url"] = cohort_series_path(data.course)
    response = render(
        request,
        "courses/course.html",
        context,
    )
    mark_cohort_page(request, response)
    return response


def course_family_view(request: HttpRequest, course_slug: str) -> HttpResponse:
    try:
        family = course_family_page_data(course_slug)
    except Http404:
        # A small fixture/management shim for old edition-slug requests. Public
        # links are generated from the family/identifier route below.
        request.cache_view_override = "courses.views.course.course_view"  # type: ignore[attr-defined]
        return course_view(request, course_slug)
    request._resolved_course_family_slug = family.slug  # type: ignore[attr-defined]
    if INVITE_QUERY_PARAM in request.GET:
        # A personal invite link (courses/services/invite_links.py).  The query
        # keeps this request out of both page caches, so the view always sees it.
        remember_invite_visit(request, family_campaign(family))
    context = course_family_page_context(family, request.user, path=request.path)
    campaign = context["family_registration"].campaign
    if (
        campaign is not None
        and not context.get("enrolled_cohort")
        and getattr(settings, "REGISTRATION_ON_COURSE_PAGE", True)
    ):
        # The course page hosts the registration (owner decision 2026-12-06):
        # its ``#register`` section shows the visitor's state, and its forms
        # post to the campaign URL, which redirects back here.
        from courses.views.registration_panel import registration_panel_context

        # The family's state names the section's decision ("Join the 2026
        # cohort", "Start self-paced"); an application course keeps its own.
        course_state = (
            context.get("family_course_state") if context.get("family_state_driven") else None
        )
        context.update(
            registration_panel_context(
                request,
                campaign,
                page_path=request.path,
                form_heading=course_state.primary_label if course_state is not None else "",
                self_paced_start_url=(
                    context.get("materials_url", "")
                    if course_state is not None and context.get("materials_on_platform")
                    else ""
                ),
            )
        )
        context["registration_section"] = True
        context["family_registration_href"] = "#register"
        # The primary action's own register links jump to the section too.
        campaign_url = reverse("registration_campaign", args=[campaign.slug])
        # A link that names an intent ("Start self-paced", "Just notify me")
        # becomes ``#register-<intent>``: the section's script presets the
        # form's hidden intent from it (courses/registration.js).
        context["family_register_self_paced_href"] = "#register-self_paced"
        context["family_register_notify_href"] = "#register-notify"
        action = context.get("family_action")
        if action is not None:
            changes = {}
            for field in ("href", "secondary_href"):
                local = _on_page_register_href(getattr(action, field, ""), campaign_url)
                if local:
                    changes[field] = local
            if changes:
                context["family_action"] = dataclasses.replace(action, **changes)
    # No resource/tracker promo on a course page (owner 2026-12-09: "please
    # remove that from the course pages").  The worksheets keep their
    # course_slug for the /resources catalogue.
    # The link preview: the course's in-app social card (/courses/<slug>/social).
    context["og_image_url"] = og_image_url("course", family.slug, course_card_from_course(family))
    return render(
        request,
        "courses/course_family.html",
        context,
    )


def _on_page_register_href(href: str, campaign_url: str) -> str:
    """``#register`` (or ``#register-<intent>``) for a link to this page's own campaign."""

    if href == campaign_url:
        return "#register"
    prefix = f"{campaign_url}?intent="
    if href.startswith(prefix):
        return f"#register-{href.removeprefix(prefix)}"
    return ""
