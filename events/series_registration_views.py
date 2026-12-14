"""Write routes for the public event-series page.

Members register in one click; a signed-out visitor registers through the same
modal as the single event page, and the emailed link confirms the address
before seats are taken in every eligible session (onboarding.handlers.series).
"""

from __future__ import annotations

from community_base.events.models import EventSeries
from community_base.events.registration import cancel_series_registration
from community_base.kernel.access import can_access
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from accounts.navigation import login_url_for_path
from onboarding import entry

from .registration import (
    commit_series_register_batch,
    load_series_register_batch,
    skip_series_session,
)
from .series_registration import series_signup_available


def _series(slug: str) -> EventSeries:
    series = EventSeries.objects.filter(slug=slug, is_active=True).first()
    if series is None or not series_signup_available(series):
        raise Http404("Event series not found.")
    return series


def _series_path(slug: str) -> str:
    return reverse("event-series-detail", kwargs={"slug": slug})


@csrf_exempt
@never_cache
@require_POST
def register(request: HttpRequest, slug: str) -> HttpResponse:
    # The authenticated one-click path reads its series, sessions, seats and
    # questionnaire inputs in a single standby statement and only writes in
    # the commit (intake series-register-post-deep); the signed-out branch
    # below keeps the shared modal entrance.
    if request.user.is_authenticated:
        batch = load_series_register_batch(slug, request.user)
        page = reverse("event-series-detail", kwargs={"slug": batch.slug})
        # The one-click form in the registration modal carries the token
        # (signed-in pages are never shared); checked the way the single
        # event registration checks it.
        from django.middleware.csrf import CsrfViewMiddleware

        csrf_failure = CsrfViewMiddleware(lambda _req: HttpResponse()).process_view(
            request, lambda *_args, **_kwargs: HttpResponse(), (), {}
        )
        if csrf_failure is not None:
            return csrf_failure
        if not can_access(request.user, batch.series_required_level):
            raise PermissionDenied("This series requires additional access.")
        if batch.needs_questionnaire:
            return entry.begin(
                request,
                "series",
                context={"series": str(batch.series_id)},
                email=request.user.email,
            )
        commit_series_register_batch(batch, request.user)
        return redirect(page)
    # A signed-out visitor reaches this POST from the registration modal's
    # email form, which carries no token so the series page stays free of
    # CSRF cookies in the shared page cache.  A series the visitor cannot
    # access keeps the sign-in-first flow, as does a post without an address
    # (never the modal's gated form); a typed address goes through the shared
    # onboarding entrance, like the single event page's email form.
    series = _series(slug)
    page = _series_path(series.slug)
    if not can_access(request.user, series):
        return redirect(login_url_for_path(page))
    email = str(request.POST.get("email") or "").strip()
    if not email:
        return redirect(login_url_for_path(page))
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email

    try:
        validate_email(email)
    except ValidationError:
        return redirect(f"{page}?registered=invalid_email")
    from accounts.services.newsletter_consent import UNDECIDED_REGISTRATION_CONSENT_REQUIRED

    display_name = str(request.POST.get("display_name") or "").strip()[:200]
    agreed = request.POST.get("newsletter_consent") in {"on", "true", "1", "yes"}
    if UNDECIDED_REGISTRATION_CONSENT_REQUIRED and not agreed:
        return redirect(f"{page}?registered=newsletter_required")
    return entry.begin(
        request,
        "series",
        context={"series": str(series.pk)},
        answers={"display_name": display_name},
        email=email,
        newsletter=agreed,
    )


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
