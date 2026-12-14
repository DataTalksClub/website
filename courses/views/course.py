import dataclasses

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.urls import reverse

from content.social_images.subjects import course_card_from_course, og_image_url
from core.robots import mark_cohort_page
from courses.services.invite_links import (
    INVITE_QUERY_PARAM,
    remember_invite_visit,
)
from courses.views.course_page_context import (
    cohort_public_cache_entry,
    cohort_public_or_none,
    cohort_series_path,
    course_family_request_context,
    course_page_context,
    course_page_data,
)
from courses.views.homework_context import batch_homework_default_reads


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

    batch_homework_default_reads(
        [cohort_public_cache_entry(course_slug, cohort_identifier)],
        user=request.user,
    )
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


def _render_cohort_page(
    request: HttpRequest,
    course_slug: str,
    cohort_identifier: str | int | None,
    public: dict | None = None,
) -> HttpResponse:
    data = course_page_data(course_slug, request.user, cohort_identifier, public=public)
    # The canonical-URL context processor reads the routed cohort from here
    # instead of loading the same row again.
    request._resolved_cohort = data.course  # type: ignore[attr-defined]
    # Cohort pages stay noindex whatever their cache class (core.robots).
    mark_cohort_page(request)
    context = course_page_context(data, request=request)
    # A cohort page ends on one closing call: the Academy stripe the Courses
    # section carries, not that and the site-wide tour band in a row.
    context["hide_tour_cta"] = True
    # The series link is a public value of the cohort (intake 8885c3d4): two
    # statements on every render before, anonymous misses included.
    public = data.public or {}
    context["cohort_events_url"] = (
        public["series_path"] if "series_path" in public else cohort_series_path(data.course)
    )
    response = render(
        request,
        "courses/course.html",
        context,
    )
    # A past cohort's counts are frozen history (intake 769f237b): no new
    # registration can move them, so a count write must not re-render the
    # page -- the same rule as a past event (COUNT_FREE_RESPONSE_ATTR).  The
    # stored entry is then kept for a day and skips the count-freshness check.
    if context.get("is_past_cohort"):
        from core.page_cache import COUNT_FREE_RESPONSE_ATTR

        setattr(response, COUNT_FREE_RESPONSE_ATTR, True)
    mark_cohort_page(request, response)
    return response


def course_family_view(request: HttpRequest, course_slug: str) -> HttpResponse:
    context = course_family_request_context(course_slug, request.user, request.path)
    if context is None:
        # A dated edition slug (``/courses/de-zoomcamp-2026``) duplicates the
        # family page and its cohort archive, so it answers with the same
        # permanent redirect to the evergreen family URL as the root alias
        # (``/de-zoomcamp-2026``), keeping citations on one URL.
        from courses.views.course_aliases import _cohort_by_slug, _permanent_redirect

        pair = _cohort_by_slug(course_slug)
        if pair is not None:
            return _permanent_redirect(
                request, reverse("course_family", kwargs={"course_slug": pair[0]})
            )
        # A small fixture/management shim for old edition-slug requests. Public
        # links are generated from the family/identifier route below.
        request.cache_view_override = "courses.views.course.course_view"  # type: ignore[attr-defined]
        return course_view(request, course_slug)
    family = context["course_family"]
    request._resolved_course_family_slug = family.slug  # type: ignore[attr-defined]
    _attach_family_cohort_paths(family, context)
    campaign = context["family_registration"].campaign
    if INVITE_QUERY_PARAM in request.GET:
        # A personal invite link (courses/services/invite_links.py).  The query
        # keeps this request out of both page caches, so the view always sees
        # it; reuse the campaign already resolved inside ``context`` instead of
        # querying Cohort + RegistrationCampaign a second time.
        remember_invite_visit(request, campaign)
    if (
        campaign is not None
        and not context.get("enrolled_cohort")
        and getattr(settings, "REGISTRATION_ON_COURSE_PAGE", True)
    ):
        # The course page hosts the registration (owner decision 2026-12-06):
        # its ``#register`` section shows the visitor's state, and its forms
        # post to the campaign URL, which redirects back here.
        from courses.views.registration_panel import (
            enable_flash_ack,
            registration_panel_context,
        )

        # Show a pending confirm flash without saving the session on this GET.
        enable_flash_ack(request)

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
                family=family,
                family_first_module_url=(
                    context.get("materials_url", "") if context.get("materials_on_platform") else ""
                ),
            )
        )
        context["registration_section"] = True
        context["family_registration_href"] = "#register"
        # The primary action's own register links jump to the section too.
        campaign_url = reverse("registration_campaign", args=[campaign.slug])
        # A link that names an intent ("Start self-paced", "Notify me")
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
    # The link preview: the course's in-app social card (/courses/<slug>/social),
    # precomputed inside the shared public entry so signed-in renders never
    # rebuild the synced people catalogue per worker.
    if "og_image_url" not in context:
        context["og_image_url"] = og_image_url(
            "course", family.slug, course_card_from_course(family)
        )
    response = render(
        request,
        "courses/course_family.html",
        context,
    )
    if context.get("registration_section"):
        from courses.views.registration_panel import attach_flash_ack

        attach_flash_ack(request, response)
    return response


def _family_cohort_path(family_slug: str, identifier) -> str:
    """The canonical ``<family>/<identifier>`` cohort path, without the resolver.

    The same shape the ``cohort`` route serves (and the cohort page's own
    ``cohort_page_url`` uses): a plain string so the family landing's
    per-row links render without a ``{% url %}`` pass each.
    """

    return f"/courses/{family_slug}/{identifier}"


def _attach_family_cohort_paths(family, context: dict) -> None:
    """Precompute the family landing's per-row cohort links as plain strings.

    The past-editions pills, the current/previous edition rows and the
    self-paced card each link to a cohort page; resolving the ``cohort``
    route once per row on every signed-in render (the public body is cached,
    this shell is not) is pure resolver overhead on top of an unchanged
    path.  The cohorts come from the request's own fresh copy of the shared
    public value, so annotating them never leaks into another request (the
    same pattern the cohort page's ``cohort_page_url`` uses).
    """

    self_paced = context.get("self_paced_cohort")
    context["family_self_paced_url"] = (
        _family_cohort_path(family.slug, self_paced.identifier)
        if self_paced is not None and getattr(self_paced, "identifier", None)
        else ""
    )
    cohorts: list = []
    state = context.get("family_course_state")
    if state is not None:
        cohorts.extend(getattr(edition, "cohort", None) for edition in (state.past_editions or ()))
    current = context.get("current_edition_row")
    if current is not None:
        cohorts.append(getattr(current, "cohort", None))
    cohorts.extend(
        getattr(row, "cohort", None) for row in (context.get("previous_edition_rows") or ())
    )
    for cohort in cohorts:
        identifier = getattr(cohort, "identifier", None)
        if cohort is not None and identifier:
            cohort.cohort_page_url = _family_cohort_path(family.slug, identifier)


def _on_page_register_href(href: str, campaign_url: str) -> str:
    """``#register`` (or ``#register-<intent>``) for a link to this page's own campaign."""

    if href == campaign_url:
        return "#register"
    prefix = f"{campaign_url}?intent="
    if href.startswith(prefix):
        return f"#register-{href.removeprefix(prefix)}"
    return ""
