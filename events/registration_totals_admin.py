"""Admin read of event registration totals, one row per event.

``site_count`` reuses
:func:`events.queries._registration_counts_by_event_id` -- exactly what the
public "N registered" number reads: provider rows
(``event_registrants.EventRegistration`` with
``ELIGIBLE_PROVIDER_STATUSES``) plus native rows
(``community_base.events.EventRegistration`` with ``COUNTED_NATIVE_STATUSES``),
minus the native rows already present in the provider data.  The raw
per-status counts of both tables ride along so an operator can see what the
site count leaves out; ``no_dedup_count`` is the eligible-plus-counted sum
before dedup, ``all_status_count`` counts every row of both tables.
"""

from __future__ import annotations

from typing import Any

from community_base.events.models import Event
from community_base.events.models import EventRegistration as NativeRegistration
from django.db.models import Count

from event_registrants.models import EventRegistration as ProviderRegistration
from events.lifecycle import derived_status, is_published
from events.queries import (
    COUNTED_NATIVE_STATUSES,
    ELIGIBLE_PROVIDER_STATUSES,
    _registration_counts_by_event_id,
)

MAX_TOP = 1000


class EventRegistrationTotalsError(Exception):
    """Domain error mapped to HTTP status codes by management_api."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def _parse_top(raw: Any) -> int | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    try:
        top = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise EventRegistrationTotalsError(
            400, "invalid_top", "top must be a positive integer."
        ) from exc
    if top < 1 or top > MAX_TOP:
        raise EventRegistrationTotalsError(
            400, "invalid_top", f"top must be between 1 and {MAX_TOP}."
        )
    return top


def _published_only(raw: Any) -> bool:
    return str(raw or "").strip().lower() in {"1", "true", "yes"}


def _provider_counts(event_ids: list[Any]) -> dict[Any, dict[str, Any]]:
    """``{event_id: {"by_status": {"provider:status": n}, "eligible": n, "total": n}}``."""
    counts: dict[Any, dict[str, Any]] = {}
    if not event_ids:
        return counts
    for row in (
        ProviderRegistration.objects.filter(event_id__in=event_ids)
        .order_by()
        .values("event_id", "provider", "status")
        .annotate(total=Count("id"))
    ):
        entry = counts.setdefault(row["event_id"], {"by_status": {}, "eligible": 0, "total": 0})
        key = f"{row['provider']}:{row['status']}"
        entry["by_status"][key] = int(row["total"] or 0)
        entry["total"] += int(row["total"] or 0)
    eligible = ProviderRegistration.objects.filter(ELIGIBLE_PROVIDER_STATUSES).filter(
        event_id__in=event_ids
    )
    for row in eligible.order_by().values("event_id").annotate(total=Count("id")):
        counts.setdefault(row["event_id"], {"by_status": {}, "eligible": 0, "total": 0})[
            "eligible"
        ] = int(row["total"] or 0)
    return counts


def _native_counts(event_ids: list[Any]) -> dict[Any, dict[str, Any]]:
    """``{event_id: {"by_status": {status: n}, "counted": n, "total": n}}``."""
    counts: dict[Any, dict[str, Any]] = {}
    if not event_ids:
        return counts
    for row in (
        NativeRegistration.objects.filter(event_id__in=event_ids)
        .order_by()
        .values("event_id", "status")
        .annotate(total=Count("id"))
    ):
        entry = counts.setdefault(row["event_id"], {"by_status": {}, "counted": 0, "total": 0})
        entry["by_status"][str(row["status"])] = int(row["total"] or 0)
        entry["total"] += int(row["total"] or 0)
    counted = NativeRegistration.objects.filter(
        event_id__in=event_ids, status__in=COUNTED_NATIVE_STATUSES
    )
    for row in counted.order_by().values("event_id").annotate(total=Count("id")):
        counts.setdefault(row["event_id"], {"by_status": {}, "counted": 0, "total": 0})[
            "counted"
        ] = int(row["total"] or 0)
    return counts


def event_registration_totals(
    payload: dict[str, Any] | None = None, *, context: Any | None = None
) -> dict[str, Any]:
    """Every event's site registration count, with raw per-status counts and grand totals."""
    del context
    params = dict(payload or {})
    top = _parse_top(params.get("top"))
    only_published = _published_only(params.get("published_only"))

    events = list(Event.objects.order_by("-start_datetime", "pk"))
    if only_published:
        events = [event for event in events if is_published(event)]
    event_ids = [event.pk for event in events]
    site_counts = _registration_counts_by_event_id(event_ids)
    provider = _provider_counts(event_ids)
    native = _native_counts(event_ids)

    items: list[dict[str, Any]] = []
    for event in events:
        provider_entry = provider.get(event.pk, {"by_status": {}, "eligible": 0, "total": 0})
        native_entry = native.get(event.pk, {"by_status": {}, "counted": 0, "total": 0})
        site_count = int(site_counts.get(event.pk, 0))
        no_dedup = int(provider_entry["eligible"]) + int(native_entry["counted"])
        all_status = int(provider_entry["total"]) + int(native_entry["total"])
        items.append(
            {
                "event_id": event.pk,
                "identity_id": str(event.content_id) if event.content_id else "",
                "public_id": event.public_id,
                "slug": event.slug,
                "title": event.title,
                "status": derived_status(event),
                "is_published": bool(is_published(event)),
                "start_datetime": event.start_datetime.isoformat()
                if event.start_datetime is not None
                else "",
                "site_count": site_count,
                "no_dedup_count": no_dedup,
                "all_status_count": all_status,
                "provider": provider_entry,
                "native": native_entry,
            }
        )
    items.sort(key=lambda item: (-item["site_count"], -(item["public_id"] or 0)))
    totals = {
        "events": len(items),
        "site_total": sum(item["site_count"] for item in items),
        "no_dedup_total": sum(item["no_dedup_count"] for item in items),
        "all_status_total": sum(item["all_status_count"] for item in items),
    }
    if top is not None:
        items = items[:top]
    return {
        "events": items,
        "totals": totals,
        "top": top,
        "published_only": only_published,
    }
