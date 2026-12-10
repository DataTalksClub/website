"""Studio adapters for event management capabilities."""

from __future__ import annotations

import base64
import json
import uuid
from typing import Any

from community_base.kernel.services import ServiceContext
from django.http import (
    HttpResponse,
    HttpResponseForbidden,
    HttpResponseNotAllowed,
    HttpResponseRedirect,
    JsonResponse,
)
from django.urls import reverse
from django.utils.http import content_disposition_header

from accounts.studio_authorization import (
    StudioAuthenticationRequired,
    StudioAuthorizationDenied,
    authorize_studio_request,
)
from accounts.studio_sessions import session_reference
from events.admin_services import EventAdminError
from events.picture_services import download_event_picture
from events.pictures import EventPictureRequired
from management_auth.models import APIRateAdmission
from management_auth.rate_limits import RateLimitExceeded, RateLimitUnavailable, admit
from management_registry import CAPABILITY_REGISTRY
from studio.auth import _safe_login_redirect, capability_required


def _payload(request: Any) -> dict[str, Any]:
    if request.content_type == "application/json" and request.body:
        decoded = json.loads(request.body.decode("utf-8"))
        return decoded if isinstance(decoded, dict) else {}
    return {k: v for k, v in request.POST.items() if k != "csrfmiddlewaretoken"}


def _run(
    request: Any,
    key: str,
    payload: dict[str, Any],
    *,
    event_id: uuid.UUID | None = None,
    series_ref: str | None = None,
    short: str | None = None,
    status: int = 200,
) -> JsonResponse:
    capability = CAPABILITY_REGISTRY.require(key)
    context = ServiceContext.from_current(actor_ref=f"staff:{request.user.pk}")
    try:
        if event_id is not None:
            result = capability.service(payload, event_id=event_id, context=context)
        elif series_ref is not None:
            result = capability.service(payload, series_ref=series_ref, context=context)
        elif short is not None:
            result = capability.service(payload, short=short, context=context)
        else:
            result = capability.service(payload, context=context)
    except EventAdminError as exc:
        return JsonResponse({"error": {"code": exc.code, "message": str(exc)}}, status=exc.status)
    except EventPictureRequired as exc:
        message = "The picture upload is empty: send a PNG, JPEG or WebP image."
        return JsonResponse({"error": {"code": exc.code, "message": message}}, status=409)
    return JsonResponse(result, status=status)


@capability_required("events.manage.list")
def event_list(request: Any) -> JsonResponse:
    return _run(request, "events.manage.list", request.GET.dict())


@capability_required("events.manage.create")
def event_create(request: Any) -> JsonResponse:
    """Create an event.  The uploaded picture (banner) is optional.

    A JSON body may carry ``"picture": {"image_base64", "content_type"}``; a
    multipart form may carry a ``picture`` file field (and
    ``speakers`` as repeated fields or one comma-separated value).
    """
    payload = _payload(request)
    if request.content_type != "application/json":
        speakers = [
            item.strip()
            for value in request.POST.getlist("speakers")
            for item in value.split(",")
            if item.strip()
        ]
        if speakers:
            payload["speakers"] = speakers
        upload = request.FILES.get("picture")
        if upload is not None:
            payload["picture"] = {
                "image_base64": base64.b64encode(upload.read()).decode("ascii"),
                "content_type": upload.content_type or "",
            }
        else:
            payload.pop("picture", None)
    return _run(request, "events.manage.create", payload, status=201)


@capability_required("events.manage.detail")
def event_detail(request: Any, event_id: uuid.UUID) -> JsonResponse:
    return _run(request, "events.manage.detail", {}, event_id=event_id)


@capability_required("events.manage.update")
def event_update(request: Any, event_id: uuid.UUID) -> JsonResponse:
    return _run(request, "events.manage.update", _payload(request), event_id=event_id)


@capability_required("events.manage.publish")
def event_publish(request: Any, event_id: uuid.UUID) -> JsonResponse:
    return _run(request, "events.manage.publish", {}, event_id=event_id)


@capability_required("events.manage.cancel")
def event_cancel(request: Any, event_id: uuid.UUID) -> JsonResponse:
    return _run(request, "events.manage.cancel", _payload(request), event_id=event_id)


@capability_required("events.manage.complete")
def event_complete(request: Any, event_id: uuid.UUID) -> JsonResponse:
    return _run(request, "events.manage.complete", _payload(request), event_id=event_id)


@capability_required("events.manage.banner")
def event_banner(request: Any, event_id: uuid.UUID) -> JsonResponse:
    return _run(request, "events.manage.banner", _payload(request), event_id=event_id)


@capability_required("events.manage.pictures")
def event_pictures(request: Any, event_id: uuid.UUID) -> JsonResponse | HttpResponseRedirect:
    """Render the event's off-site picture now (the "Generate picture" button).

    A JSON call gets the rendered variants back.  The button on the event
    identity page posts a form: it stores the card (the page's og:image) and
    returns to that page, which says whether it worked.
    """
    if request.content_type == "application/json":
        return _run(request, "events.manage.pictures", _payload(request), event_id=event_id)
    response = _run(
        request, "events.manage.pictures", {"variants": ["card"], "store": True}, event_id=event_id
    )
    outcome = "generated" if response.status_code == 200 else "failed"
    target = reverse("studio:event-identity-detail", kwargs={"event_id": event_id})
    return HttpResponseRedirect(f"{target}?picture={outcome}")


def event_picture_download(request: Any, event_id: uuid.UUID) -> HttpResponse:
    """Read-only PNG download for staff who can view the Studio event identity."""
    capability = CAPABILITY_REGISTRY.require("events.identity.detail")
    try:
        request.studio_principal = authorize_studio_request(
            request_user=request.user,
            session_reference=session_reference(request),
            capability=capability,
        )
    except StudioAuthenticationRequired:
        if session_reference(request):
            return HttpResponseForbidden("Studio access denied")
        return _safe_login_redirect(request)
    except StudioAuthorizationDenied:
        return HttpResponseForbidden("Studio access denied")
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    target = reverse("studio:event-identity-detail", kwargs={"event_id": event_id})
    try:
        admit(
            cost_class=APIRateAdmission.CostClass.WRITE,
            cost=1,
            invalid_prefix=f"studio-picture:{request.user.pk}",
        )
    except (RateLimitExceeded, RateLimitUnavailable):
        return HttpResponseRedirect(f"{target}?picture=download-rate-limited#event-picture-heading")
    context = ServiceContext.from_current(actor_ref=f"staff:{request.user.pk}")
    try:
        result = download_event_picture(
            {"format": request.POST.get("download", "")},
            event_id=event_id,
            context=context,
        )
    except EventAdminError as exc:
        outcome = "download-unpublished" if exc.code == "event_not_published" else "download-failed"
        return HttpResponseRedirect(f"{target}?picture={outcome}#event-picture-heading")
    variant = result["variant"]
    platform = result["format"]
    picture = result["pictures"][variant]
    response = HttpResponse(
        base64.b64decode(picture["image_base64"]), content_type=picture["content_type"]
    )
    filename = f"event-{result['public_id']}-{platform}.png"
    disposition = content_disposition_header(True, filename)
    if disposition is not None:
        response["Content-Disposition"] = disposition
    return response


@capability_required("events.manage.registrants.export")
def event_registrants(request: Any, event_id: uuid.UUID) -> JsonResponse:
    return _run(request, "events.manage.registrants.export", request.GET.dict(), event_id=event_id)


@capability_required("events.manage.attendance.import")
def event_attendance(request: Any, event_id: uuid.UUID) -> JsonResponse:
    return _run(request, "events.manage.attendance.import", _payload(request), event_id=event_id)


@capability_required("events.manage.message")
def event_message(request: Any, event_id: uuid.UUID) -> JsonResponse:
    return _run(request, "events.manage.message", _payload(request), event_id=event_id)


@capability_required("events.manage.reminders")
def event_reminders(request: Any, event_id: uuid.UUID) -> JsonResponse:
    return _run(request, "events.manage.reminders", _payload(request), event_id=event_id)


@capability_required("events.manage.speakers.list")
def speaker_list(request: Any) -> JsonResponse:
    return _run(request, "events.manage.speakers.list", request.GET.dict())


@capability_required("events.manage.speakers.create")
def speaker_create(request: Any) -> JsonResponse:
    return _run(request, "events.manage.speakers.create", _payload(request), status=201)


@capability_required("events.manage.speakers.update")
def speaker_update(request: Any, short: str) -> JsonResponse:
    return _run(request, "events.manage.speakers.update", _payload(request), short=short)


@capability_required("events.series.list")
def series_list(request: Any) -> JsonResponse:
    return _run(request, "events.series.list", request.GET.dict())


@capability_required("events.series.create")
def series_create(request: Any) -> JsonResponse:
    return _run(request, "events.series.create", _payload(request), status=201)


@capability_required("events.series.detail")
def series_detail(request: Any, series_ref: str) -> JsonResponse:
    return _run(request, "events.series.detail", {}, series_ref=series_ref)


@capability_required("events.series.update")
def series_update(request: Any, series_ref: str) -> JsonResponse:
    return _run(request, "events.series.update", _payload(request), series_ref=series_ref)


@capability_required("events.series.attach")
def series_attach(request: Any, series_ref: str) -> JsonResponse:
    return _run(request, "events.series.attach", _payload(request), series_ref=series_ref)


@capability_required("events.series.detach")
def series_detach(request: Any, series_ref: str) -> JsonResponse:
    return _run(request, "events.series.detach", _payload(request), series_ref=series_ref)
