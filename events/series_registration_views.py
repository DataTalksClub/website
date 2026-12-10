"""Member-only write routes for the public event-series page."""

from __future__ import annotations

from community_base.events.models import EventSeries
from community_base.events.registration import cancel_series_registration
from community_base.kernel.access import can_access
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from accounts.navigation import login_url_for_path
from onboarding import entry

from .registration import register_for_event_series, skip_series_session
from .series_registration import series_signup_available


def _series(slug: str) -> EventSeries:
    series = EventSeries.objects.filter(slug=slug, is_active=True).first()
    if series is None or not series_signup_available(series):
        raise Http404("Event series not found.")
    return series


def _series_path(slug: str) -> str:
    return reverse("event-series-detail", kwargs={"slug": slug})


@never_cache
@require_POST
def register(request: HttpRequest, slug: str) -> HttpResponse:
    series = _series(slug)
    page = _series_path(series.slug)
    if not request.user.is_authenticated:
        return redirect(login_url_for_path(page))
    if not can_access(request.user, series):
        raise PermissionDenied("This series requires additional access.")
    if entry.needs_questionnaire(request.user):
        return entry.begin(
            request, "series", context={"series": str(series.pk)}, email=request.user.email
        )
    register_for_event_series(series, request.user)
    return redirect(page)


@never_cache
@require_POST
def cancel(request: HttpRequest, slug: str) -> HttpResponse:
    series = _series(slug)
    page = _series_path(series.slug)
    if not request.user.is_authenticated:
        return redirect(login_url_for_path(page))
    cancel_series_registration(series, request.user)
    return redirect(page)


@never_cache
@require_POST
def skip(request: HttpRequest, slug: str, public_id: int) -> HttpResponse:
    series = _series(slug)
    page = _series_path(series.slug)
    if not request.user.is_authenticated:
        return redirect(login_url_for_path(page))
    skip_series_session(series, request.user, public_id)
    return redirect(page)
