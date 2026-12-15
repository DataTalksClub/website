"""Authenticated JSON admin API views for event operations."""

from __future__ import annotations

import logging
import uuid
from typing import Any

from community_base.kernel.services import ServiceContext
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from core.idempotency import IdempotencyConflict, IdempotencyInProgress, execute_idempotent
from events.admin_services import DataOpsCardKey, EventAdminError
from events.picture_services import download_event_picture
from events.pictures import EventPictureRequired
from events.queries import admin_event_list
from events.registration_totals_admin import EventRegistrationTotalsError
from management_api.authentication import (
    authenticate_for_capability,
    authorize,
    complete_capability_admission,
    mark_used,
)
from management_api.concurrency import require_if_match
from management_api.dispatch import _classify_unhandled_error, admin_capability
from management_api.errors import APIError, error_response, permission_denied, strip_cors
from management_api.json_input import parse_json_object
from management_api.views import _idempotency_key, _idempotency_scope
from management_auth.models import APIPrincipal, APIRateAdmission
from management_auth.services import principal_has_permission
from management_registry import CAPABILITY_REGISTRY

logger = logging.getLogger(__name__)

BANNER_MAX_JSON_BYTES = 7 * 1024 * 1024


def _invoke(
    request: Any,
    key: str,
    payload: dict[str, Any],
    *,
    event_id: uuid.UUID | str | None = None,
    series_ref: str | None = None,
    short: str | None = None,
    status: int = 200,
) -> JsonResponse:
    capability = CAPABILITY_REGISTRY.require(key)
    identity = request.api_identity
    context = ServiceContext.from_current(
        actor_ref=f"api_principal:{identity.principal.pk}",
        idempotency_key=request.headers.get("Idempotency-Key") or None,
    )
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
        raise APIError(exc.status, exc.code, str(exc)) from exc
    except EventPictureRequired as exc:
        raise APIError(
            409, exc.code, "The picture upload is empty: send a PNG, JPEG or WebP image."
        ) from exc
    return JsonResponse(result, status=status)


@admin_capability("events.manage.list")
def event_list(request: Any) -> JsonResponse:
    try:
        result = admin_event_list(request.GET.dict())
    except EventAdminError as exc:
        raise APIError(exc.status, exc.code, str(exc)) from exc
    return JsonResponse(result, status=200)


@admin_capability("events.registrations.totals")
def event_registration_totals(request: Any) -> JsonResponse:
    """Every event's site registration count, with raw counts and grand totals."""
    capability = CAPABILITY_REGISTRY.require("events.registrations.totals")
    context = ServiceContext.from_current(
        actor_ref=f"api_principal:{request.api_identity.principal.pk}",
        idempotency_key=request.headers.get("Idempotency-Key") or None,
    )
    try:
        result = capability.service(request.GET.dict(), context=context)
    except EventRegistrationTotalsError as exc:
        raise APIError(exc.status, exc.code, str(exc)) from exc
    return JsonResponse(result, status=200)


@admin_capability("events.manage.create")
def event_create(request: Any) -> JsonResponse:
    """Create an event with its picture, or stage one chunk of that picture.

    ``{"picture_chunk": {...}}`` stages a chunk (200); the create call then
    names the staged ``picture.upload_id`` (201).  The body limit is the
    banner's, since ``picture.image_base64`` may carry the image inline.
    """
    payload = parse_json_object(request, max_bytes=BANNER_MAX_JSON_BYTES)
    if "picture_chunk" in payload:
        if request.headers.get("X-Banner-Upload-Chunk") == "1":
            payload = {**payload, "_is_continuation_chunk": True}
        return _invoke(request, "events.manage.create", payload, status=200)
    payload = {k: v for k, v in payload.items() if k != "_dataops_card_key"}
    if "dataops_card_id" in payload:
        payload["_dataops_card_key"] = _dataops_card_key(request, payload.pop("dataops_card_id"))
    return _invoke(request, "events.manage.create", payload, status=201)


def _dataops_card_key(request: Any, raw: Any) -> DataOpsCardKey:
    """The retry key for a Card; only a service principal may supply one."""
    if request.api_identity.principal.kind != APIPrincipal.Kind.SERVICE:
        raise permission_denied()
    try:
        card_id = uuid.UUID(raw) if isinstance(raw, str) else None
    except ValueError:
        card_id = None
    if card_id is None or str(card_id) != raw.lower() or card_id.variant != uuid.RFC_4122:
        raise APIError(400, "invalid_dataops_card_id", "dataops_card_id must be a UUID.")
    detail = CAPABILITY_REGISTRY.require("events.manage.detail")
    try:
        authorize(request.api_identity, detail)
    except APIError as exc:
        if exc.status != 403:
            raise
        return DataOpsCardKey(card_id, include_details=False)
    return DataOpsCardKey(card_id, include_details=True)


@admin_capability("events.manage.detail")
def event_detail(request: Any, event_id: str) -> JsonResponse:
    return _invoke(
        request, "events.manage.detail", {"view": request.GET.get("view")}, event_id=event_id
    )


@admin_capability("events.launch.send")
def event_launch(request: Any, event_id: uuid.UUID) -> JsonResponse:
    principal = request.api_identity.principal
    if not principal_has_permission(principal, "core.access_studio") or (
        principal.kind == APIPrincipal.Kind.HUMAN and not principal.user.is_staff
    ):
        raise permission_denied()
    capability = request.management_capability
    payload = parse_json_object(request, max_bytes=4096)
    if set(payload) - set(capability.admin_api.writable_fields):
        raise APIError(400, "invalid_fields", "The request fields are invalid.")
    if payload.get("confirmed") is not True:
        raise APIError(400, "confirmation_required", "Confirm the attendee announcement.")
    if "youtube_url" in payload and (
        not isinstance(payload["youtube_url"], str) or not payload["youtube_url"].strip()
    ):
        raise APIError(400, "invalid_youtube_url", "Supply a nonempty YouTube video URL.")
    key = _idempotency_key(request)
    if len(request.headers.get("If-Match", "")) > 45:
        raise APIError(400, "invalid_if_match", "If-Match must contain one strong revision ETag.")
    revision = require_if_match(request)
    context = ServiceContext.from_current(
        actor_ref=f"api_principal:{principal.pk}", idempotency_key=key
    )
    try:
        result = execute_idempotent(
            scope=_idempotency_scope(request, capability),
            key=key,
            request={"event_id": str(event_id), "revision": str(revision), **payload},
            command=lambda: capability.service(
                {**payload, "revision": revision}, event_id=event_id, context=context
            ),
        )
    except EventAdminError as exc:
        raise APIError(exc.status, exc.code, str(exc)) from exc
    except (IdempotencyConflict, IdempotencyInProgress) as exc:
        raise APIError(409, "idempotency_conflict", "The idempotency request conflicts.") from exc
    return JsonResponse({**result.value, "replayed": result.replayed}, status=202)


@admin_capability("events.manage.update")
def event_update(request: Any, event_id: str) -> JsonResponse:
    return _invoke(request, "events.manage.update", parse_json_object(request), event_id=event_id)


@admin_capability("events.manage.publish")
def event_publish(request: Any, event_id: str) -> JsonResponse:
    return _invoke(request, "events.manage.publish", {}, event_id=event_id)


@admin_capability("events.manage.cancel")
def event_cancel(request: Any, event_id: str) -> JsonResponse:
    payload = parse_json_object(request) if request.body else {}
    return _invoke(request, "events.manage.cancel", payload, event_id=event_id)


@admin_capability("events.manage.complete")
def event_complete(request: Any, event_id: str) -> JsonResponse:
    payload = parse_json_object(request) if request.body else {}
    return _invoke(request, "events.manage.complete", payload, event_id=event_id)


@admin_capability("events.manage.banner")
def event_banner(request: Any, event_id: str) -> JsonResponse:
    payload = parse_json_object(request, max_bytes=BANNER_MAX_JSON_BYTES)
    if request.headers.get("X-Banner-Upload-Chunk") == "1":
        payload = {**payload, "_is_continuation_chunk": True}
    return _invoke(request, "events.manage.banner", payload, event_id=event_id)


@admin_capability("events.manage.pictures")
def event_pictures(request: Any, event_id: str) -> JsonResponse:
    """Render the event's off-site picture variants now and return them inline."""
    payload = parse_json_object(request) if request.body else {}
    return _invoke(request, "events.manage.pictures", payload, event_id=event_id)


@csrf_exempt
def event_picture_download(request: Any, event_id: str) -> HttpResponse:
    """Read-only published artwork download authorized by ``events.manage.detail``."""
    try:
        capability = CAPABILITY_REGISTRY.require("events.manage.detail")
        identity, admission = authenticate_for_capability(
            request,
            capability,
            method_allowed=(request.method == "GET"),
            admit_cost_class=APIRateAdmission.CostClass.WRITE,
            admit_cost=1,
        )
        authorize(identity, capability)
        if request.method != "GET":
            raise APIError(
                405,
                "method_not_allowed",
                "The request method is not allowed.",
                headers={"Allow": "GET"},
            )
        complete_capability_admission(
            identity,
            admission,
            cost_class=APIRateAdmission.CostClass.WRITE,
            cost=1,
        )
        context = ServiceContext.from_current(
            actor_ref=f"api_principal:{identity.principal.pk}",
        )
        try:
            result = download_event_picture(
                {"format": request.GET.get("format", "")},
                event_id=event_id,
                context=context,
            )
        except EventAdminError as exc:
            raise APIError(exc.status, exc.code, str(exc)) from exc
        response = JsonResponse(result, status=200)
        mark_used(identity)
        strip_cors(response)
        return response
    except APIError as error:
        return error_response(request, error)
    except Exception as exc:
        logger.exception(
            "Unhandled exception in event_picture_download request_id=%s",
            getattr(request, "request_id", ""),
        )
        return error_response(request, _classify_unhandled_error(exc, "events.manage.detail"))


event_picture_download.management_api_exempt = True  # type: ignore[attr-defined]


@admin_capability("events.manage.registrants.export")
def event_registrants(request: Any, event_id: str) -> JsonResponse:
    return _invoke(
        request, "events.manage.registrants.export", request.GET.dict(), event_id=event_id
    )


@admin_capability("events.manage.attendance.import")
def event_attendance(request: Any, event_id: str) -> JsonResponse:
    return _invoke(
        request, "events.manage.attendance.import", parse_json_object(request), event_id=event_id
    )


@admin_capability("events.manage.message")
def event_message(request: Any, event_id: str) -> JsonResponse:
    return _invoke(request, "events.manage.message", parse_json_object(request), event_id=event_id)


@admin_capability("events.manage.reminders")
def event_reminders(request: Any, event_id: str) -> JsonResponse:
    payload = parse_json_object(request) if request.body else {}
    return _invoke(request, "events.manage.reminders", payload, event_id=event_id)


@admin_capability("events.manage.speakers.list")
def speaker_list(request: Any) -> JsonResponse:
    return _invoke(request, "events.manage.speakers.list", request.GET.dict())


@admin_capability("events.manage.speakers.create")
def speaker_create(request: Any) -> JsonResponse:
    return _invoke(request, "events.manage.speakers.create", parse_json_object(request), status=201)


@admin_capability("events.manage.speakers.update")
def speaker_update(request: Any, short: str) -> JsonResponse:
    return _invoke(
        request, "events.manage.speakers.update", parse_json_object(request), short=short
    )


@admin_capability("events.series.list")
def series_list(request: Any) -> JsonResponse:
    return _invoke(request, "events.series.list", request.GET.dict())


@admin_capability("events.series.create")
def series_create(request: Any) -> JsonResponse:
    return _invoke(request, "events.series.create", parse_json_object(request), status=201)


@admin_capability("events.series.detail")
def series_detail(request: Any, series_ref: str) -> JsonResponse:
    return _invoke(request, "events.series.detail", {}, series_ref=series_ref)


@admin_capability("events.series.update")
def series_update(request: Any, series_ref: str) -> JsonResponse:
    return _invoke(
        request, "events.series.update", parse_json_object(request), series_ref=series_ref
    )


@admin_capability("events.series.attach")
def series_attach(request: Any, series_ref: str) -> JsonResponse:
    return _invoke(
        request, "events.series.attach", parse_json_object(request), series_ref=series_ref
    )


@admin_capability("events.series.detach")
def series_detach(request: Any, series_ref: str) -> JsonResponse:
    return _invoke(
        request, "events.series.detach", parse_json_object(request), series_ref=series_ref
    )
