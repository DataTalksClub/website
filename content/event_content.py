"""Editorial composition for the public event surfaces.

The events the site shows are database rows, read through
:mod:`events.queries`. What this module decides is how a reader sees them: which
are still to come and which have happened, what each start time says in the
site's own timezone, and which events share a displayed calendar date.

A database that publishes no events groups none, which is a normal state: the
hub renders its empty archive rather than failing.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from django.utils import timezone

from events.lifecycle import has_started
from events.queries import (
    published_event_records,
    upcoming_event_records,
)

#: The site shows event times in one established timezone, so grouping happens
#: after conversion rather than by slicing the stored UTC string.
SITE_TIMEZONE = ZoneInfo("Europe/Berlin")

#: The icon each kind of event is drawn with. Presentation, not a record: the
#: database owns which kind an event is, this owns what that looks like, and an
#: unlisted kind still draws a calendar rather than nothing.
EVENT_TYPE_ICONS = {
    "conference": "fas fa-briefcase",
    "podcast": "fas fa-microphone-alt",
    "webinar": "fas fa-tv",
    "workshop": "fas fa-wrench",
}


@dataclass(frozen=True, slots=True)
class EventGroups:
    upcoming: tuple[dict[str, Any], ...]
    recent: tuple[dict[str, Any], ...]
    upcoming_groups: tuple[EventDateGroup, ...] = ()
    _recent_groups: tuple[EventDateGroup, ...] | None = None
    _now: datetime | None = None

    @property
    def recent_groups(self) -> tuple[EventDateGroup, ...]:
        if self._recent_groups is not None:
            return self._recent_groups
        if not self.recent:
            return ()
        return event_date_groups(list(self.recent), descending=True, now=self._now)


@dataclass(frozen=True, slots=True)
class EventDateGroup:
    """Events sharing the displayed local calendar date.

    ``key`` is deliberately a stable ISO date used only for accessible DOM
    identifiers.
    """

    key: str
    date: date
    display_date: str
    weekday: str
    events: tuple[dict[str, Any], ...]
    #: "Nov 30": the timeline's day heading.
    short_date: str = ""
    #: "Today", "Tomorrow" or "Yesterday" when the date is adjacent to the
    #: site-timezone today, otherwise "".
    relative_label: str = ""
    #: The year, only when it is not the current one (the archive spans years).
    year: str = ""


_event_groups_cache: (
    tuple[tuple[dict[str, Any], ...], date, datetime | None, EventGroups] | None
) = None
_event_groups_by_path_cache: tuple[EventGroups, dict[str, dict[str, Any]]] | None = None


def _cached_grouped_now() -> EventGroups:
    global _event_groups_cache
    records = published_event_records()
    current = timezone.now()
    if timezone.is_naive(current):
        current = timezone.make_aware(current)
    local_day = current.astimezone(SITE_TIMEZONE).date()
    cached = _event_groups_cache
    if (
        cached is not None
        and cached[0] is records
        and cached[1] == local_day
        and (cached[2] is None or current < cached[2])
    ):
        return cached[3]
    groups = _grouped(current, records=records)
    next_start = groups.upcoming[0]["starts_at_value"] if groups.upcoming else None
    _event_groups_cache = (records, local_day, next_start, groups)
    return groups


def event_groups(now: datetime | None = None) -> EventGroups:
    """Split the published events into what is coming and what has happened.

    With no explicit ``now`` the grouping is cached across requests on the
    ``published_event_records()`` tuple identity, the Europe/Berlin calendar
    date, and the next upcoming event start boundary (plus memoized within the
    request so one request's surfaces share a frozen clock).  An explicit
    ``now`` (tests pinning the boundary) always groups live.
    """

    if now is None:
        from core.request_cache import memoized

        return memoized("content.event_content.event_groups", _cached_grouped_now)
    return _grouped(now)


def _decorated(raw: dict[str, Any], current: datetime) -> dict[str, Any]:
    """One published record with the display fields every event surface reads."""

    event = {**raw, "starts_at_value": datetime.fromisoformat(raw["starts_at"])}
    local_start = event["starts_at_value"].astimezone(SITE_TIMEZONE)
    event["display_time"] = f"{local_start:%b} {local_start.day}, {local_start:%Y, %H:%M %Z}"
    event["display_date"] = f"{local_start:%b} {local_start.day}, {local_start:%Y}"
    event["display_weekday"] = f"{local_start:%a}"
    event["display_clock"] = f"{local_start:%H:%M %Z}"
    # The detail page's calendar tile and its long dateline beside it.
    event["display_month"] = f"{local_start:%b}"
    event["display_day"] = str(local_start.day)
    event["display_date_long"] = f"{local_start:%A, %B} {local_start.day}, {local_start:%Y}"
    # The event picture's own date label ("Mon 30 Nov 2026"), for the art
    # drawn in HTML by ``public/_event_art.html``.
    event["display_art_date"] = f"{local_start:%a} {local_start.day} {local_start:%b %Y}"
    event["display_clock_range"] = event["display_clock"]
    if raw.get("ends_at"):
        local_end = datetime.fromisoformat(raw["ends_at"]).astimezone(SITE_TIMEZONE)
        event["display_clock_range"] = f"{local_start:%H:%M} – {local_end:%H:%M %Z}"
    # A YouTube link on an event is its recording or live stream; the list
    # says "Recording on YouTube" only for an event that has happened.
    event["has_youtube_link"] = any("youtu" in link["url"] for link in event["links"])
    # The picture's palette: the first word of the type when it is one of
    # the four drawn kinds, else the webinar palette (as the picture does).
    kind = event["type"].split("·")[0].strip().casefold()
    event["art_kind"] = kind if kind in EVENT_TYPE_ICONS else "webinar"
    event["type_icon"] = EVENT_TYPE_ICONS.get(
        event["type"].casefold(),
        "fas fa-calendar-check",
    )
    # Upcoming until the start has passed, then listed with the recent events: the
    # shared ``events.lifecycle`` boundary, never the stored status.
    event["has_started"] = has_started(event["starts_at_value"], current)
    return event


def _tie_breaker(item: dict[str, Any]) -> tuple[str, str]:
    # Keep ties deterministic even when two events share a title-derived slug.  UUID is the
    # immutable final tie-breaker, so a source reorder cannot change the rendered catalogue.
    return item["title"].casefold(), str(item.get("identity_id", ""))


def _soonest_first(events: list[dict[str, Any]]) -> None:
    events.sort(key=_tie_breaker)
    events.sort(key=lambda item: item["starts_at_value"])


def decorate_event_record(raw: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """Decorate one published event record with display fields for public templates."""

    current = now or timezone.now()
    if timezone.is_naive(current):
        current = timezone.make_aware(current)
    return _decorated(raw, current)


def _is_hidden_series_event(raw: dict[str, Any]) -> bool:
    series = raw.get("series")
    return bool(isinstance(series, dict) and series.get("is_hidden"))


def _grouped(
    now: datetime | None, *, records: tuple[dict[str, Any], ...] | None = None
) -> EventGroups:

    current = now or timezone.now()
    if timezone.is_naive(current):
        current = timezone.make_aware(current)
    upcoming: list[dict[str, Any]] = []
    recent: list[dict[str, Any]] = []
    for raw in published_event_records() if records is None else records:
        if _is_hidden_series_event(raw):
            continue
        event = _decorated(raw, current)
        (recent if event["has_started"] else upcoming).append(event)

    _soonest_first(upcoming)
    recent.sort(key=_tie_breaker)
    recent.sort(key=lambda item: item["starts_at_value"], reverse=True)
    return EventGroups(
        tuple(upcoming),
        tuple(recent),
        event_date_groups(upcoming, now=current),
        _now=current,
    )


def upcoming_events(limit: int, now: datetime | None = None) -> tuple[dict[str, Any], ...]:
    """The next ``limit`` events, the same records as ``event_groups().upcoming[:limit]``.

    For a surface that shows only what is coming (the member home): it reads
    the few future rows (:func:`events.queries.upcoming_event_records`) rather
    than grouping the whole archive, so its cost does not grow with the past
    and does not reset whenever someone registers for any event.
    """

    current = now or timezone.now()
    if timezone.is_naive(current):
        current = timezone.make_aware(current)
    upcoming = [
        event
        for raw in upcoming_event_records(current)
        if not _is_hidden_series_event(raw)
        for event in (_decorated(raw, current),)
        if not event["has_started"]
    ]
    _soonest_first(upcoming)
    return tuple(upcoming[:limit])


def event_groups_by_path() -> dict[str, dict[str, Any]]:
    """Published events indexed by canonical path, identity-UUID path, and id token.

    Reads the already-cached ``event_groups()`` so callers (person profiles,
    wiki topic reading) resolve event paths in memory with zero extra queries.
    """

    global _event_groups_by_path_cache
    groups = event_groups()
    cached = _event_groups_by_path_cache
    if cached is not None and cached[0] is groups:
        return cached[1]
    index: dict[str, dict[str, Any]] = {}
    for event in (*groups.upcoming, *groups.recent):
        public_path = event.get("public_path")
        if isinstance(public_path, str) and public_path:
            index[public_path] = event
            parts = public_path.split("/")
            if len(parts) >= 3 and parts[1] == "events" and parts[2]:
                index.setdefault(f"id:{parts[2]}", event)
        identity_id = event.get("identity_id")
        slug = event.get("slug")
        if identity_id:
            index.setdefault(f"id:{identity_id}", event)
            if slug:
                index[f"/events/{identity_id}/{slug}"] = event
    _event_groups_by_path_cache = (groups, index)
    return index


def resolve_event_by_path(
    path: str, by_path: dict[str, dict[str, Any]] | None = None
) -> dict[str, Any] | None:
    """Resolve one ``/events/<public_id|identity_uuid>/<slug>`` path in memory."""

    index = by_path if by_path is not None else event_groups_by_path()
    event = index.get(path)
    if event is not None:
        return event
    parts = path.split("/")
    if len(parts) >= 3 and parts[1] == "events" and parts[2]:
        return index.get(f"id:{parts[2]}")
    return None


def event_timeline_groups(paths: Iterable[str]) -> tuple[EventDateGroup, ...]:
    """The published events these public paths address, as timeline day groups.

    For a list of chosen events drawn through ``public/_event_timeline.html``
    (a person's events, a topic's events).  Either path form an event answers
    to is accepted (canonical ``/events/<public_id>/<slug>`` or legacy
    ``/events/<identity_uuid>/<slug>``); a path this database publishes nothing
    for is skipped.  The events are the same decorated records /events draws,
    newest day first, upcoming and past mixed.
    """

    by_path = event_groups_by_path()
    chosen_by_path: dict[str, dict[str, Any]] = {}
    for path in paths:
        event = resolve_event_by_path(path, by_path)
        if event is not None:
            chosen_by_path[event["public_path"]] = event
    if not chosen_by_path:
        return ()
    chosen = sorted(
        chosen_by_path.values(),
        key=lambda event: event["starts_at_value"],
        reverse=True,
    )
    return event_date_groups(chosen, descending=True)


_RELATIVE_DAYS = {0: "Today", 1: "Tomorrow", -1: "Yesterday"}


def event_date_groups(
    events: list[dict[str, Any]],
    *,
    descending: bool = False,
    now: datetime | None = None,
) -> tuple[EventDateGroup, ...]:
    """Group already-split events by the calendar date a reader sees."""

    today = (now or timezone.now()).astimezone(SITE_TIMEZONE).date()
    grouped: dict[date, list[dict[str, Any]]] = {}
    for event in events:
        local_date = event["starts_at_value"].astimezone(SITE_TIMEZONE).date()
        grouped.setdefault(local_date, []).append(event)

    return tuple(
        EventDateGroup(
            key=local_date.isoformat(),
            date=local_date,
            display_date=f"{local_date:%b} {local_date.day}, {local_date:%Y}",
            weekday=local_date.strftime("%A"),
            events=tuple(items),
            short_date=f"{local_date:%b} {local_date.day}",
            relative_label=_RELATIVE_DAYS.get((local_date - today).days, ""),
            year="" if local_date.year == today.year else str(local_date.year),
        )
        for local_date, items in sorted(grouped.items(), reverse=descending)
    )
