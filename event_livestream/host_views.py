"""End a prepared broadcast only on the host's explicit confirmation."""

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

from . import dapier
from .models import EventLivestream
from .recovery import provider_payload
from .services import event_ref

CONFIRMATION_SALT = "event_livestream.host_stream.finish"


def _can_finish(row: EventLivestream) -> bool:
    return bool(
        row.mode == EventLivestream.Mode.AUTO
        and row.state
        in {
            EventLivestream.State.PREPARED,
            EventLivestream.State.LIVE,
            EventLivestream.State.SENT,
        }
        and row.provider_ready
        and row.prepared_for_start == row.event.start_datetime
        and row.broadcast_id
        and row.stream_id
        and row.zoom_meeting_id
    )


def _confirmation(row: EventLivestream, request: HttpRequest) -> dict[str, dict[str, str] | str]:
    return {
        "target": provider_payload(row, event_ref(row.event)),
        "start": row.event.start_datetime.isoformat(),
        "host": str(request.user.pk),
    }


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


def _page(
    request: HttpRequest, row: EventLivestream, *, error: str = "", status: int = 200
) -> HttpResponse:
    confirmation = None
    if _can_finish(row):
        confirmation = signing.dumps(_confirmation(row, request), salt=CONFIRMATION_SALT)
    response = render(
        request,
        "event_livestream/host_stream.html",
        {"stream": row, "confirmation": confirmation, "error": error},
        status=status,
    )
    response["X-Robots-Tag"] = "noindex, nofollow"
    response["Referrer-Policy"] = "no-referrer"
    return response


def _finish(request: HttpRequest, card_id: UUID) -> HttpResponse:
    try:
        submitted = signing.loads(
            request.POST.get("confirm", ""), salt=CONFIRMATION_SALT, max_age=900
        )
    except signing.SignatureExpired:
        return _page(
            request,
            _stream(card_id),
            error="Confirmation expired. Please confirm again.",
            status=409,
        )
    except signing.BadSignature:
        return HttpResponseBadRequest("Open the stream control again to confirm.")
    with transaction.atomic():
        row = _stream(card_id, lock=True)
        if submitted != _confirmation(row, request):
            return HttpResponseBadRequest("The confirmed broadcast no longer matches this event.")
        if row.state == EventLivestream.State.FINISHED:
            return redirect("host-stream-control", card_id=card_id)
        if not _can_finish(row):
            return _page(request, row, error="This stream is unavailable to end.", status=409)
        requested_at = timezone.now()
        try:
            result = dapier.call("finish", provider_payload(row, event_ref(row.event)))
        except dapier.DapierError:
            return _page(
                request, row, error="Could not confirm the end. You can try again.", status=502
            )
        if result.get("finished") is not True:
            return _page(request, row, error="YouTube has yet to confirm the end.", status=409)
        row.state = EventLivestream.State.FINISHED
        row.finish_requested_at = row.finish_requested_at or requested_at
        row.finish_confirmed_at = timezone.now()
        row.save(
            update_fields=("state", "finish_requested_at", "finish_confirmed_at", "updated_at")
        )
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
        return _finish(request, card_id)
    return _page(request, _stream(card_id))
