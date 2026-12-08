"""Application services for managing EventSeries via Studio and Management API."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import time
from typing import Any

from community_base.events.models import (
    EVENT_SERIES_VISIBILITY_CHOICES,
    SERIES_CADENCES,
    VISIBILITY_PUBLIC,
    Event,
    EventSeries,
)
from community_base.events.series_lookup import EventSeriesLookupStatus, resolve_event_series
from community_base.events.services import detach_event_from_series
from community_base.kernel.services import ServiceContext
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.utils.text import slugify

from core.audit import AuditWriteContext, record_audit_event
from core.models import AuditEvent

from .admin_services import EventAdminError

_VALID_VISIBILITIES = {choice for choice, _ in EVENT_SERIES_VISIBILITY_CHOICES}
_VALID_CADENCES = {choice for choice, _ in SERIES_CADENCES}


def _parse_bool(raw: Any, *, field: str, default: bool) -> bool:
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered in {"true", "1", "yes", "on"}:
            return True
        if lowered in {"false", "0", "no", "off"}:
            return False
    raise EventAdminError(f"{field} must be a boolean.", status=400, code="invalid_boolean")


def _parse_optional_int(raw: Any, *, field: str) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise EventAdminError(f"{field} must be an integer.", status=400, code="invalid_integer")
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise EventAdminError(
            f"{field} must be an integer.", status=400, code="invalid_integer"
        ) from exc


def _parse_optional_time(raw: Any, *, field: str) -> time | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, time):
        return raw
    if isinstance(raw, str):
        try:
            return time.fromisoformat(raw.strip())
        except ValueError as exc:
            raise EventAdminError(
                f"{field} must be HH:MM or HH:MM:SS.", status=400, code="invalid_time"
            ) from exc
    raise EventAdminError(f"{field} must be HH:MM or HH:MM:SS.", status=400, code="invalid_time")


def _serialize_series(series: EventSeries, *, include_events: bool = False) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": series.pk,
        "name": series.name,
        "title": series.name,
        "slug": series.slug,
        "description": series.description,
        "cadence": series.cadence,
        "day_of_week": series.day_of_week,
        "start_time": series.start_time.strftime("%H:%M") if series.start_time else None,
        "timezone": series.timezone,
        "is_active": series.is_active,
        "visibility": series.visibility,
        "public_path": f"/events/series/{series.slug}",
        "event_count": series.event_count,
        "published_event_count": series.published_event_count,
        "created_at": series.created_at.isoformat() if series.created_at else None,
        "updated_at": series.updated_at.isoformat() if series.updated_at else None,
    }
    if include_events:
        events = list(series.events.order_by("start_datetime", "pk"))
        data["events"] = [
            {
                "id": str(event.content_id) if event.content_id else None,
                "pk": event.pk,
                "public_id": event.public_id,
                "slug": event.slug,
                "title": event.title,
                "status": event.status,
                "starts_at": event.start_datetime.isoformat(),
                "series_position": event.series_position,
                "public_path": (
                    f"/events/{event.public_id}/{event.slug}" if event.public_id is not None else ""
                ),
            }
            for event in events
        ]
    return data


def _require_series(series_ref: str | int) -> EventSeries:
    lookup = resolve_event_series(series_ref)
    if lookup.status is EventSeriesLookupStatus.FOUND and lookup.event_series is not None:
        return lookup.event_series
    raise EventAdminError("Event series not found.", status=404, code="series_not_found")


def _require_event(raw_event_ref: Any) -> Event:
    if raw_event_ref is None or str(raw_event_ref).strip() == "":
        raise EventAdminError("event_id is required.", status=400, code="event_id_required")
    text = str(raw_event_ref).strip()
    if text.isdigit():
        event = Event.objects.filter(public_id=int(text)).first()
        if event is not None:
            return event
    try:
        parsed_uuid = uuid.UUID(text)
    except ValueError:
        parsed_uuid = None
    if parsed_uuid is not None:
        event = Event.objects.filter(content_id=parsed_uuid).first()
        if event is not None:
            return event
    event = Event.objects.filter(slug=text).first()
    if event is not None:
        return event
    raise EventAdminError("Event not found.", status=404, code="event_not_found")


def _audit(
    action: str,
    series: EventSeries,
    *,
    context: ServiceContext | None,
    metadata: dict[str, Any] | None = None,
) -> None:
    record_audit_event(
        action=action,
        target_type="event_series",
        target_id=None,
        target_label=f"{series.pk}:{series.slug}",
        outcome=AuditEvent.Outcome.SUCCEEDED,
        context=AuditWriteContext.for_actor_ref(context or ServiceContext.from_current()),
        metadata={"series_id": series.pk, **(metadata or {})},
    )


def list_event_series(
    payload: Mapping[str, Any] | None = None,
    *,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    del context
    params = payload or {}
    qs = EventSeries.objects.all().order_by("-created_at", "pk")
    visibility = str(params.get("visibility") or "").strip()
    if visibility:
        if visibility not in _VALID_VISIBILITIES:
            raise EventAdminError(
                "Invalid visibility filter.", status=400, code="invalid_visibility"
            )
        qs = qs.filter(visibility=visibility)
    if "is_active" in params and params.get("is_active") not in (None, ""):
        is_active_filter = _parse_bool(params.get("is_active"), field="is_active", default=True)
        qs = qs.filter(is_active=is_active_filter)
    items = [_serialize_series(series) for series in qs]
    return {"items": items, "total_count": len(items)}


def get_event_series_detail(
    payload: Mapping[str, Any] | None = None,
    *,
    series_ref: str | int,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    del payload, context
    series = _require_series(series_ref)
    return {"series": _serialize_series(series, include_events=True)}


def create_event_series(
    payload: Mapping[str, Any],
    *,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    name = str(payload.get("name") or payload.get("title") or "").strip()
    if not name:
        raise EventAdminError("name is required.", status=400, code="name_required")
    raw_slug = str(payload.get("slug") or "").strip()
    slug = slugify(raw_slug or name)[:300]
    if not slug:
        raise EventAdminError("slug could not be derived.", status=400, code="invalid_slug")
    description = str(payload.get("description") or "")
    cadence = str(payload.get("cadence") or "none").strip()
    if cadence not in _VALID_CADENCES:
        raise EventAdminError("Invalid cadence.", status=400, code="invalid_cadence")
    day_of_week = _parse_optional_int(payload.get("day_of_week"), field="day_of_week")
    start_time = _parse_optional_time(payload.get("start_time"), field="start_time")
    tz = str(payload.get("timezone") or "Europe/Berlin").strip() or "Europe/Berlin"
    is_active = _parse_bool(payload.get("is_active"), field="is_active", default=True)
    visibility = str(payload.get("visibility") or VISIBILITY_PUBLIC).strip()
    if visibility not in _VALID_VISIBILITIES:
        raise EventAdminError("Invalid visibility.", status=400, code="invalid_visibility")

    series = EventSeries(
        name=name,
        slug=slug,
        description=description,
        cadence=cadence,
        day_of_week=day_of_week,
        start_time=start_time,
        timezone=tz,
        is_active=is_active,
        visibility=visibility,
    )
    try:
        series.full_clean()
        with transaction.atomic():
            series.save()
    except DjangoValidationError as exc:
        raise EventAdminError("; ".join(exc.messages), status=400, code="validation_error") from exc
    except IntegrityError as exc:
        raise EventAdminError(
            "An event series with that slug already exists.", status=409, code="slug_conflict"
        ) from exc

    _audit("events.series.created", series, context=context, metadata={"slug": series.slug})
    return {"series": _serialize_series(series, include_events=True)}


def update_event_series(
    payload: Mapping[str, Any],
    *,
    series_ref: str | int,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    series = _require_series(series_ref)
    if "name" in payload or "title" in payload:
        name = str(payload.get("name") or payload.get("title") or "").strip()
        if not name:
            raise EventAdminError("name cannot be empty.", status=400, code="name_required")
        series.name = name
    if "slug" in payload and payload.get("slug") is not None:
        slug = slugify(str(payload.get("slug")).strip())[:300]
        if not slug:
            raise EventAdminError("slug cannot be empty.", status=400, code="invalid_slug")
        series.slug = slug
    if "description" in payload and payload.get("description") is not None:
        series.description = str(payload.get("description"))
    if "cadence" in payload and payload.get("cadence") is not None:
        cadence = str(payload.get("cadence")).strip()
        if cadence not in _VALID_CADENCES:
            raise EventAdminError("Invalid cadence.", status=400, code="invalid_cadence")
        series.cadence = cadence
    if "day_of_week" in payload:
        series.day_of_week = _parse_optional_int(payload.get("day_of_week"), field="day_of_week")
    if "start_time" in payload:
        series.start_time = _parse_optional_time(payload.get("start_time"), field="start_time")
    if "timezone" in payload and payload.get("timezone"):
        series.timezone = str(payload.get("timezone")).strip()
    if "is_active" in payload:
        series.is_active = _parse_bool(
            payload.get("is_active"), field="is_active", default=series.is_active
        )
    if "visibility" in payload and payload.get("visibility") is not None:
        visibility = str(payload.get("visibility")).strip()
        if visibility not in _VALID_VISIBILITIES:
            raise EventAdminError("Invalid visibility.", status=400, code="invalid_visibility")
        series.visibility = visibility

    try:
        series.full_clean()
        with transaction.atomic():
            series.save()
    except DjangoValidationError as exc:
        raise EventAdminError("; ".join(exc.messages), status=400, code="validation_error") from exc
    except IntegrityError as exc:
        raise EventAdminError(
            "An event series with that slug already exists.", status=409, code="slug_conflict"
        ) from exc

    _audit("events.series.updated", series, context=context, metadata={"slug": series.slug})
    return {"series": _serialize_series(series, include_events=True)}


def attach_event_to_series_admin(
    payload: Mapping[str, Any],
    *,
    series_ref: str | int,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    series = _require_series(series_ref)
    event = _require_event(payload.get("event_id") or payload.get("event"))
    position = _parse_optional_int(payload.get("position"), field="position")
    with transaction.atomic():
        locked = Event.objects.get(pk=event.pk)
        if position is None and locked.event_series_id != series.pk:
            taken = list(
                Event.objects.filter(
                    event_series=series, series_position__isnull=False
                ).values_list("series_position", flat=True)
            )
            position = (max(taken) + 1) if taken else 1
        locked.event_series = series
        if position is not None:
            locked.series_position = position
        locked.save(update_fields=["event_series", "series_position", "updated_at"])
        event = locked
    _audit(
        "events.series.event_attached",
        series,
        context=context,
        metadata={"event_id": str(event.content_id or event.pk), "public_id": event.public_id},
    )
    return {
        "series": _serialize_series(series, include_events=True),
        "attached_event_id": str(event.content_id) if event.content_id else None,
        "attached_public_id": event.public_id,
    }


def detach_event_from_series_admin(
    payload: Mapping[str, Any],
    *,
    series_ref: str | int,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    series = _require_series(series_ref)
    event = _require_event(payload.get("event_id") or payload.get("event"))
    if event.event_series_id != series.pk:
        raise EventAdminError(
            "Event does not belong to this series.", status=409, code="event_not_in_series"
        )
    with transaction.atomic():
        detach_event_from_series(event)
    _audit(
        "events.series.event_detached",
        series,
        context=context,
        metadata={"event_id": str(event.content_id or event.pk), "public_id": event.public_id},
    )
    return {
        "series": _serialize_series(series, include_events=True),
        "detached_event_id": str(event.content_id) if event.content_id else None,
        "detached_public_id": event.public_id,
    }
