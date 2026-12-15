"""Read-only guidance for existing private host Calendar links."""

from __future__ import annotations

from uuid import UUID

from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseNotFound,
)
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from accounts.identity_resolution import identity_state_eligible

from .models import EventLivestream


def _stream(card_id: UUID) -> EventLivestream:
    rows = EventLivestream.objects.select_related("event").filter(
        source_ref=f"dataops:card:{card_id}"
    )
    # A stale Card URL must never select between two occurrences.
    candidates = list(rows[:2])
    if len(candidates) != 1:
        raise Http404
    return candidates[0]


@never_cache
@require_http_methods(["GET", "HEAD"])
@login_required(login_url="account_login")
def host_stream(request: HttpRequest, card_id: UUID) -> HttpResponse:
    if (
        not identity_state_eligible(request.user)
        or not EmailAddress.objects.filter(
            user_id=request.user.pk,
            user__is_staff=True,
            user__is_active=True,
            email__iexact=settings.EVENT_LIVESTREAM_HOST_EMAIL,
            verified=True,
        ).exists()
    ):
        return HttpResponseNotFound("Stream control unavailable.")
    response = render(request, "event_livestream/host_stream.html", {"stream": _stream(card_id)})
    response["X-Robots-Tag"] = "noindex, nofollow"
    response["Referrer-Policy"] = "no-referrer"
    return response
