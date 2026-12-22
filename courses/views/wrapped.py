from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_safe

from core.mail_context import site_url
from courses.share_links import linkedin_share_url, x_share_url
from courses.views.wrapped_context import (
    get_user_wrapped_statistics,
    shareable_user_wrapped_context,
    visible_wrapped_statistics,
    wrapped_page_context,
    wrapped_page_display_name,
    wrapped_twitter_text,
)
from courses.wrapped_statistics.measurement import (
    CHANNEL_PARAMETER,
    SHARE_CHANNELS,
    Channel,
    Metric,
    landing_channel,
    record_browser_action,
)
from courses.wrapped_statistics.share import (
    active_share,
    create_share,
    public_share_statistics,
    render_share_card,
    resolve_share,
    revoke_share,
    sharing_open,
)


def wrapped_view(request: HttpRequest, year: int) -> HttpResponse:
    """
    Main view for DataTalks.Club Wrapped - only shows pre-calculated statistics.

    Args:
        year: The year to display wrapped statistics for

    Note: Only displays data if WrappedStatistics exists with is_visible=True
    """
    canonical_url = f"{site_url()}{reverse('wrapped', args=[year])}"
    wrapped_stats = visible_wrapped_statistics(year)
    if wrapped_stats is None:
        context = {
            "year": year,
            "no_data": True,
            "canonical_url": canonical_url,
        }
        response = render(
            request,
            "courses/wrapped.html",
            context,
        )
        return response

    context = wrapped_page_context(request, year, wrapped_stats)
    context["canonical_url"] = canonical_url
    response = render(
        request,
        "courses/wrapped.html",
        context,
    )
    return response


@login_required
def user_wrapped_view(request: HttpRequest, year: int, student_id: int) -> HttpResponse:
    """One member's Wrapped, readable by that member and by staff only.

    `student_id` is the sequential account primary key, so this route is
    enumerable by construction.  A member's own year in review is member data:
    it is shown to its owner, and to staff who can already see the same figures
    in Studio.  Anyone else gets the same 404 as a member id that does not
    exist, so the route cannot be used to probe which ids are real.

    Members can publish an opt-in recap at a separate opaque URL.
    """

    if not _may_view_wrapped(request, student_id):
        raise Http404("No wrapped statistics found.")

    User = get_user_model()
    user = get_object_or_404(User, id=student_id)

    user_wrapped = get_user_wrapped_statistics(year, user)
    if user_wrapped is None:
        context = {
            "year": year,
            "display_name": wrapped_page_display_name(user),
            "no_activity": True,
        }
        response = render(
            request,
            "courses/user_wrapped.html",
            context,
        )
        return response

    context = shareable_user_wrapped_context(year, user, user_wrapped)
    context.update(_member_share_context(request, year, user_wrapped))
    response = render(
        request,
        "courses/user_wrapped.html",
        context,
    )
    return response


def _may_view_wrapped(request: HttpRequest, student_id: int) -> bool:
    viewer = request.user
    if viewer.pk == student_id:
        return True
    return bool(viewer.is_staff or viewer.is_superuser)


def _member_share_context(request: HttpRequest, year: int, user_wrapped) -> dict:
    """The share panel's state: only the member themself may manage a share."""

    stats = user_wrapped.wrapped
    context: dict[str, bool | str] = {"can_manage_share": False}
    if request.user.pk != user_wrapped.user_id or not sharing_open(stats):
        return context
    share = active_share(request.user, year)
    context["can_manage_share"] = True
    if share is not None:
        share_url = request.build_absolute_uri(reverse("wrapped_shared", args=[year, share.token]))
        context["share_url"] = share_url
        context["x_share_url"] = reverse("wrapped_share_click", args=[year, Channel.X])
        context["linkedin_share_url"] = reverse(
            "wrapped_share_click", args=[year, Channel.LINKEDIN]
        )
    return context


@login_required
@require_POST
def wrapped_share_create_view(request: HttpRequest, year: int) -> HttpResponse:
    """The member's explicit opt-in: mint (or reuse) their own share link."""

    user_wrapped = get_user_wrapped_statistics(year, request.user)
    if user_wrapped is None or not sharing_open(user_wrapped.wrapped):
        raise Http404("No wrapped statistics found.")
    create_share(request.user, year)
    return redirect("user_wrapped", year=year, student_id=request.user.pk)


@login_required
@require_POST
def wrapped_share_revoke_view(request: HttpRequest, year: int) -> HttpResponse:
    """Stop sharing: the link stops working at once and for good."""

    revoke_share(request.user, year)
    return redirect("user_wrapped", year=year, student_id=request.user.pk)


@never_cache
@login_required
@require_safe
def wrapped_share_click_view(request: HttpRequest, year: int, channel: str) -> HttpResponse:
    """Count a member's share click and hand off to the selected platform."""
    if channel not in SHARE_CHANNELS:
        raise Http404("Unknown share channel.")
    share = active_share(request.user, year)
    if share is None or (user_wrapped := public_share_statistics(share)) is None:
        raise Http404("No shared Wrapped found.")

    source = Channel(channel)
    path = reverse("wrapped_shared", args=[year, share.token])
    share_url = request.build_absolute_uri(f"{path}?{urlencode({CHANNEL_PARAMETER: source})}")
    if source == Channel.X:
        target = x_share_url(wrapped_twitter_text(year, user_wrapped), share_url)
    else:
        target = linkedin_share_url(share_url)
    record_browser_action(request, year, Metric.CLICK, source)
    return redirect(target)


@never_cache
@require_safe
def shared_wrapped_view(request: HttpRequest, year: int, token: str) -> HttpResponse:
    """Render the member's opted-in Wrapped without a login or a cache."""

    resolved = resolve_share(year, token)
    if resolved is None:
        raise Http404("No shared Wrapped found.")
    share, user_wrapped = resolved
    context = shareable_user_wrapped_context(year, share.user, user_wrapped, public=True)
    channel = landing_channel(request)
    context["card_url"] = request.build_absolute_uri(
        reverse("wrapped_shared_card", args=[year, token])
    )
    if channel != Channel.DIRECT:
        context["card_url"] += f"?{urlencode({CHANNEL_PARAMETER: channel})}"
    context["share_page_url"] = request.build_absolute_uri(request.path)
    response = render(request, "courses/shared_wrapped.html", context)
    record_browser_action(request, year, Metric.PLAY, channel)
    return response


@never_cache
@require_safe
def shared_wrapped_card_view(request: HttpRequest, year: int, token: str) -> HttpResponse:
    resolved = resolve_share(year, token)
    if resolved is None:
        raise Http404("No shared Wrapped found.")
    share, user_wrapped = resolved
    display_name = wrapped_page_display_name(share.user, user_wrapped.display_name)
    response = HttpResponse(
        render_share_card(year, display_name, user_wrapped),
        content_type="image/png",
        headers={"X-Robots-Tag": "noindex, nofollow"},
    )

    if request.GET.get("download") == "1":
        response["Content-Disposition"] = f'attachment; filename="dtc-wrapped-{year}.png"'
    if request.headers.get("Sec-Fetch-Dest") in {None, "document", "empty"}:
        record_browser_action(request, year, Metric.DOWNLOAD, landing_channel(request))
    return response
