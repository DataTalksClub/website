"""Page-bounded reads for the public archive."""

from datetime import datetime
from functools import lru_cache
from typing import Any

from community_base.events.models import VISIBILITY_HIDDEN, Event
from django.db.models import Q

from .lifecycle import PUBLISHED_STATUSES, has_started
from .queries import (
    _REGISTRATION_STAMP_POSITIONS,
    _published,
    _published_records_stamp,
    _record,
    _registration_counts_by_event_id,
    _speaker_paths,
)

EventStamp = tuple[tuple[int, str], ...]
_HIDDEN_SERIES = Q(event_series__is_active=True, event_series__visibility=VISIBILITY_HIDDEN)


def _base_stamp(stamp: EventStamp) -> EventStamp:
    return tuple(
        part for index, part in enumerate(stamp) if index not in _REGISTRATION_STAMP_POSITIONS
    )


@lru_cache(maxsize=8)
def _archive_order(stamp: EventStamp) -> tuple[tuple[int, datetime], ...]:
    del stamp
    headers = list(
        Event.objects.filter(status__in=PUBLISHED_STATUSES)
        .exclude(_HIDDEN_SERIES)
        .order_by()
        .values_list("pk", "start_datetime", "title", "content_id")
    )
    # Match event_groups().recent, including Python's Unicode casefold order
    # for titles at the same instant, independently of the database collation.
    headers.sort(key=lambda row: (row[2].casefold(), str(row[3]), row[0]))
    headers.sort(key=lambda row: row[1], reverse=True)
    return tuple((pk, start) for pk, start, _, _ in headers)


def past_event_ids(now: datetime) -> tuple[int, ...]:
    """Order lightweight headers first, applying the exact start boundary per request."""
    return tuple(
        pk
        for pk, start in _archive_order(_base_stamp(_published_records_stamp()))
        if has_started(start, now)
    )


@lru_cache(maxsize=64)
def _page_base_records(stamp: EventStamp, ids: tuple[int, ...]) -> dict[int, dict[str, Any]]:
    del stamp
    rows = list(_published().filter(pk__in=ids).exclude(_HIDDEN_SERIES))
    paths = _speaker_paths() if rows else {}
    return {event.pk: _record(event, paths) for event in rows}


@lru_cache(maxsize=64)
def _page_registration_counts(stamp: EventStamp, ids: tuple[int, ...]) -> dict[int, int]:
    del stamp
    return _registration_counts_by_event_id(ids)


def past_event_records(ids: tuple[int, ...]) -> tuple[dict[str, Any], ...]:
    """Read the selected page using the catalogue's existing write dependencies."""
    if not ids:
        return ()
    stamp = _published_records_stamp()
    records = _page_base_records(_base_stamp(stamp), ids)
    counts = _page_registration_counts(stamp, tuple(pk for pk in ids if pk in records))
    return tuple(
        {**records[pk], "registration_count": counts.get(pk, 0)} for pk in ids if pk in records
    )
