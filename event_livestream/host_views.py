"""Private, explicitly confirmed finish for the host's Calendar entry."""

from __future__ import annotations

from uuid import UUID

from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import transaction
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseNotFound,
)
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from accounts.identity_resolution import identity_state_eligible

from . import recovery
from .models import EventLivestream

CONFIRMATION_SALT = "event_livestream.host_stream.finish"


def _confirmation(row: EventLivestream, user_id: str) -> list[int | str]:
    return [row.pk, row.broadcast_id, user_id]


def _can_finish(row: EventLivestream) -> bool:
    return bool(
        row.managed_recovery
        and row.broadcast_id
        and row.live_at
        and row.state != EventLivestream.State.FINISHED
    )


def _stream(card_id: UUID, *, lock: bool = False) -> EventLivestream:
    rows = EventLivestream.objects.select_related("event").filter(
        source_ref=f"dataops:card:{card_id}"
    )
    if lock:
        rows = rows.select_for_update(of=("self",))
    # A stale Card URL must never select between two occurrences.
    candidates = list(rows[:2])
    if len(candidates) != 1:
        raise Http404
    return candidates[0]


def _record_finish(request: HttpRequest, card_id: UUID) -> HttpResponse:
    try:
        submitted = signing.loads(
            request.POST.get("confirm", ""), salt=CONFIRMATION_SALT, max_age=900
        )
    except signing.BadSignature:
        return HttpResponseBadRequest("Open the stream control again to confirm.")
    with transaction.atomic():
        row = _stream(card_id, lock=True)
        if submitted != _confirmation(row, str(request.user.pk)):
            return HttpResponseBadRequest("The confirmed broadcast no longer matches this event.")
        if _can_finish(row):
            recovery.request_finish(row, timezone.now())
    return redirect("host-stream-control", card_id=card_id)


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
@login_required(login_url="account_login")
@csrf_protect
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
    if request.method == "POST":
        return _record_finish(request, card_id)
    row = _stream(card_id)
    confirmation = None
    if _can_finish(row) and not row.finish_requested_at:
        confirmation = signing.dumps(
            _confirmation(row, str(request.user.pk)), salt=CONFIRMATION_SALT
        )
    response = render(
        request, "event_livestream/host_stream.html", {"stream": row, "confirmation": confirmation}
    )
    response["X-Robots-Tag"] = "noindex, nofollow"
    response["Referrer-Policy"] = "no-referrer"
    return response
