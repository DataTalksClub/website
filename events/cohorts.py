"""Course cohort attachment and native event Q&A room resolution.

An event's cohort is one ``event_registrants.EventCohort`` row.  This module is
the one place that reads it into the shape the public pages and the admin API
use, the one place that writes it, and the one place that decides which
website Q&A room an event's "Q&A" link opens:

* A series owns one shared room, and a curated cohort host can supply that room.
* An occurrence may use a separate room, which stays available if it is detached.
* A standalone event opens its own room unless it shares its cohort's host room.

Q&A rooms are always the website's own (``event_qna``); no external Q&A
service is ever a link target.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from community_base.events.models import Event
from community_base.kernel.access import can_access
from django.db import DEFAULT_DB_ALIAS, router, transaction
from django.db.models import Q
from django.utils import timezone

from courses.models import Cohort
from event_qna.models import EventQnaSession
from event_registrants.models import EventCohort

from .lifecycle import has_ended, is_published
from .registration import normalize_future_published_event

#: The admin API and the ``dtc`` CLI name a cohort ``<course-slug>/<cohort-identifier>``,
#: the same two segments as its public page ``/courses/<course-slug>/<cohort-identifier>``.
COHORT_REF_HELP = "<course-slug>/<cohort-identifier>, e.g. de-zoomcamp/2027"


class UnknownEventCohort(ValueError):
    """A cohort reference that names no ``courses.Cohort`` row."""


def parse_cohort_ref(raw: str) -> tuple[str, str]:
    """Split ``"de-zoomcamp/2027"`` (or ``"/courses/de-zoomcamp/2027"``) into its two parts."""

    text = str(raw).strip().strip("/")
    if text.startswith("courses/"):
        text = text.removeprefix("courses/")
    course_slug, separator, identifier = text.partition("/")
    if not separator or not course_slug or not identifier or "/" in identifier:
        raise UnknownEventCohort(f"A cohort is named {COHORT_REF_HELP}; got {raw!r}.")
    return course_slug, identifier


def resolve_cohort(course_slug: str, identifier: str) -> Cohort:
    cohort = (
        Cohort.objects.select_related("course")
        .filter(course__slug=course_slug, identifier=identifier)
        .first()
    )
    if cohort is None:
        raise UnknownEventCohort(
            f"Unknown cohort {course_slug}/{identifier}: no cohort with that course slug "
            "and identifier."
        )
    return cohort


def cohort_ref(cohort: Cohort) -> str:
    return f"{cohort.course.slug}/{cohort.identifier}"


def cohort_link(event: Event) -> EventCohort | None:
    try:
        return event.cohort_link  # type: ignore[attr-defined, no-any-return]
    except EventCohort.DoesNotExist:
        return None


def cohort_entry(event: Event) -> dict[str, Any] | None:
    """The event's cohort as the pages and the API read it, or ``None``."""

    link = cohort_link(event)
    if link is None:
        return None
    cohort = link.cohort
    return {
        "ref": cohort_ref(cohort),
        "course_slug": cohort.course.slug,
        "identifier": cohort.identifier,
        "title": cohort.title,
        "path": cohort.canonical_url_path,
        "hosts_qna": link.hosts_cohort_qna,
    }


def cohort_qna_host(cohort: Cohort | int) -> EventCohort | None:
    """The cohort's Q&A host link, or ``None`` when the cohort shares no room."""

    cohort_id = cohort if isinstance(cohort, int) else cohort.pk
    return (
        EventCohort.objects.select_related("event")
        .filter(cohort_id=cohort_id, hosts_cohort_qna=True)
        .first()
    )


def _leave_cohort(event: Event, link: EventCohort) -> None:
    """Unlink ``event`` from its cohort and from the course series that link created.

    Assigning a cohort puts the event into the cohort's course series
    (:func:`ensure_cohort_series`), so unlinking takes it back out: it stops
    sharing the course room and keeps its own. A series the event joined some
    other way is left alone.
    """

    from community_base.events.services import detach_event_from_series

    from event_registrants.models import CohortSignupEvents

    link.delete()
    series_id = event.event_series_id
    if (
        series_id is not None
        and CohortSignupEvents.objects.filter(
            cohort_id=link.cohort_id, event_series_id=series_id
        ).exists()
    ):
        detach_event_from_series(event)
    _touch(event)


@transaction.atomic
def set_event_cohort(
    event: Event, ref: str | None, *, hosts_qna: bool | None = None
) -> EventCohort | None:
    """Link ``event`` to the cohort ``ref`` names; ``None`` or ``""`` unlinks it.

    ``hosts_qna=True`` makes this event the cohort's Q&A host (the previous
    host, if any, stops being one); ``False`` stops it hosting; ``None`` keeps
    the current flag while the cohort is unchanged and clears it when the
    event moves to another cohort.
    """

    current = cohort_link(event)
    if ref is None or not str(ref).strip():
        if hosts_qna:
            raise UnknownEventCohort("An event must belong to a cohort to host its Q&A.")
        if current is not None:
            _leave_cohort(event, current)
        return None
    cohort = resolve_cohort(*parse_cohort_ref(ref))
    if current is not None and current.cohort_id == cohort.pk:
        link = current
        flag = link.hosts_cohort_qna if hosts_qna is None else hosts_qna
    else:
        if current is not None:
            _leave_cohort(event, current)
        link = EventCohort(event=event, cohort=cohort)
        flag = bool(hosts_qna)
    if flag:
        EventCohort.objects.filter(cohort=cohort, hosts_cohort_qna=True).exclude(
            event=event
        ).update(hosts_cohort_qna=False, updated_at=timezone.now())
    link.hosts_cohort_qna = flag
    link.save()
    if event.event_series_id is None:
        ensure_cohort_series(cohort, event)
    if flag:
        _ensure_curated_room_owner(event)
    _touch(event)
    return link


def _ensure_curated_room_owner(event: Event) -> None:
    """Keep an additional cohort host's room separate from the series default."""
    override = (
        event.event_series_id is not None
        and EventCohort.objects.filter(
            event__event_series_id=event.event_series_id,
            hosts_cohort_qna=True,
            event__qna_session__is_event_override=False,
        )
        .exclude(event=event)
        .exists()
    )
    room, _created = EventQnaSession.objects.get_or_create(
        event=event,
        defaults={"state": EventQnaSession.State.OPEN, "is_event_override": override},
    )
    if override and not room.is_event_override:
        room.is_event_override = True
        room.save(update_fields=("is_event_override", "updated_at"))


def cohort_series_identity(cohort: Any) -> tuple[str, str]:
    """The course cohort series' name and slug (shared with the backfill)."""

    return (
        f"{cohort.course.title} ({cohort.identifier})",
        f"{cohort.course.slug}-{cohort.identifier}",
    )


def ensure_cohort_series(cohort: Any, event: Event) -> None:
    """Put ``event`` into its cohort's course series, creating it on first use.

    The ordinary Studio/API cohort assignment and the backfill share one
    policy: community-base ``reconcile_package_cohort_events``. The cohort's
    one-to-one ``CohortSignupEvents`` binding is locked first, so two
    concurrent assignments for a fresh cohort create one series. An event
    already in another series keeps it (the caller checks), and an event still
    missing a type, a speaker or a description is left for an operator: the
    write would trip the PostgreSQL completeness rule at COMMIT.
    """

    from community_base.events.series_sync import reconcile_package_cohort_events
    from community_base.events.services import series_occurrence_joined

    from event_registrants.models import CohortSignupEvents
    from events.publication import completeness_gaps

    if completeness_gaps(event):
        return
    CohortSignupEvents.objects.get_or_create(cohort=cohort)
    signup = (
        CohortSignupEvents.objects.select_for_update(of=("self",))
        .select_related("event_series")
        .get(cohort=cohort)
    )
    series_name, series_slug = cohort_series_identity(cohort)
    report = reconcile_package_cohort_events(
        events=[event],
        series_name=series_name,
        series_slug=series_slug,
        existing_series=signup.event_series,
    )
    if report.series_id is None:
        return
    if signup.event_series_id is None:
        CohortSignupEvents.objects.filter(pk=signup.pk).update(event_series_id=report.series_id)
    event.refresh_from_db(
        fields=("event_series", "series_position", "status", "start_datetime", "end_datetime")
    )
    # This is the live assignment path. The historical backfill calls the
    # reconciliation helper directly, without triggering invitations.
    if event.pk in report.linked_event_ids and event.event_series_id == report.series_id:
        from event_qna.series_rooms import ensure_series_room

        ensure_series_room(report.series_id)
        normalize_future_published_event(event, now=timezone.now())
        series_occurrence_joined(event)


def _touch(event: Event) -> None:
    """Drop ``event``'s cached cohort link so this instance re-reads it.

    The event row itself is not written: the public records' cache stamp
    reads the ``EventCohort`` rows directly (``events.queries``), and an
    untouched event row never trips the completeness triggers on a legacy
    event that is still missing a description.
    """

    event._state.fields_cache.pop("cohort_link", None)


@transaction.atomic
def set_cohort_qna_host(event: Event, hosts_qna: bool) -> EventCohort:
    """Make (or stop making) an already-linked event its cohort's Q&A host."""

    link = cohort_link(event)
    if link is None:
        raise UnknownEventCohort("An event must belong to a cohort to host its Q&A.")
    result = set_event_cohort(event, cohort_ref(link.cohort), hosts_qna=hosts_qna)
    assert result is not None
    return result


# --------------------------------------------------------------------------
# Which Q&A room an event's link opens
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class QnaLink:
    """Where an event's "Q&A" link goes.  ``path`` is a website path, never external."""

    path: str
    #: True when the room is shared with the event series or cohort.
    shared: bool
    #: The course cohort's title when the room is hosted by one of its events.
    cohort_title: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"path": self.path, "shared": self.shared, "cohort_title": self.cohort_title}


def qna_path(event: Event) -> str:
    return f"/events/{event.public_id}/{event.slug}/qna/"


@dataclass(frozen=True, slots=True)
class QnaRoom:
    session: EventQnaSession
    cohort_host: EventCohort | None = None

    @property
    def shared(self) -> bool:
        return self.session.series_id is not None or self.cohort_host is not None


def series_qna_path(session: EventQnaSession) -> str:
    return f"/events/series/qna/{session.pk}/"


def can_attend_qna(event: Event, user: Any = None) -> bool:
    return (
        event.public_id is not None
        and is_published(event)
        and can_access(user, event)
        and (event.event_series is None or can_access(user, event.event_series))
    )


def _can_share_host_room(event: Event) -> bool:
    if event.public_id is None or not is_published(event):
        return False
    series = event.event_series
    return can_access(None, event) or (
        series is not None and event.required_level == series.required_level
    )


def resolve_qna_rooms(
    events: list[Event], *, using: str = DEFAULT_DB_ALIAS
) -> dict[int, QnaRoom | None]:
    """Resolve each occurrence to one native room in a fixed number of queries.

    A separate occurrence room wins. For a curated course Q&A, retain its
    existing host room as the series default. Other series own their room
    directly, so adding, moving or deleting occurrences leaves it intact.
    """

    preloaded: dict[int, QnaRoom | None] | None = {}
    for event in events:
        resolved, room = _preloaded_standalone_room(event)
        if not resolved:
            preloaded = None
            break
        assert preloaded is not None
        preloaded[event.pk] = room
    if preloaded is not None:
        return preloaded

    links = {event.pk: cohort_link(event) for event in events if event.event_series_id is None}
    cohort_ids = {link.cohort_id for link in links.values() if link is not None}
    series_ids = {event.event_series_id for event in events if event.event_series_id is not None}
    # One statement reads the occurrences' own rooms, the series rooms and the
    # rooms of the events that host a curated cohort Q&A (with their cohort
    # link, cohort and series), so a series occurrence costs no extra query.
    session_filter = Q(event_id__in={event.pk for event in events}) | Q(series_id__in=series_ids)
    sessions = EventQnaSession.objects.using(using)
    if series_ids or cohort_ids:
        session_filter |= Q(event__cohort_link__hosts_cohort_qna=True) & (
            Q(event__event_series_id__in=series_ids)
            | Q(event__cohort_link__cohort_id__in=cohort_ids)
        )
        sessions = sessions.select_related("event__event_series", "event__cohort_link__cohort")
    own_sessions: dict[int, EventQnaSession] = {}
    series_rooms: dict[int, QnaRoom] = {}
    hosts: list[tuple[EventCohort, EventQnaSession]] = []
    joined = bool(series_ids or cohort_ids)
    for session in sessions.filter(session_filter):
        if session.event_id is not None:
            own_sessions[session.event_id] = session
            session_event = session.event if joined else None
            link = cohort_link(session_event) if session_event is not None else None
            if (
                session_event is not None
                and link is not None
                and link.hosts_cohort_qna
                and (session_event.event_series_id in series_ids or link.cohort_id in cohort_ids)
            ):
                hosts.append((link, session))
        if session.series_id is not None:
            series_rooms[session.series_id] = QnaRoom(session)
    hosts.sort(key=lambda item: item[0].pk)

    curated_series: dict[int, QnaRoom] = {}
    curated_cohorts: dict[int, QnaRoom] = {}
    for host, host_session in hosts:
        curated_room = QnaRoom(host_session, host)
        if (
            host.event.event_series_id is not None
            and not host_session.is_event_override
            and _can_share_host_room(host.event)
        ):
            curated_series.setdefault(host.event.event_series_id, curated_room)
        if can_attend_qna(host.event) and _room_is_linkable(host_session):
            curated_cohorts.setdefault(host.cohort_id, curated_room)

    rooms: dict[int, QnaRoom | None] = {}
    for event in events:
        own = own_sessions.get(event.pk)
        if own is not None and own.is_event_override:
            rooms[event.pk] = QnaRoom(own)
        elif event.event_series_id is not None:
            rooms[event.pk] = curated_series.get(event.event_series_id) or series_rooms.get(
                event.event_series_id
            )
        else:
            link = links[event.pk]
            room = curated_cohorts.get(link.cohort_id) if link is not None else None
            rooms[event.pk] = room or (QnaRoom(own) if own is not None else None)
    return rooms


def resolve_qna_room(event: Event, *, using: str = DEFAULT_DB_ALIAS) -> QnaRoom | None:
    return resolve_qna_rooms([event], using=using)[event.pk]


def _room_is_linkable(session: EventQnaSession) -> bool:
    return session.state == EventQnaSession.State.OPEN or (
        session.state == EventQnaSession.State.CLOSED and session.q_total > 0
    )


def _attendee_link(event: Event, room: QnaRoom | None, user: Any = None) -> QnaLink | None:
    if room is None or not can_attend_qna(event, user):
        return None
    session = room.session
    if not _room_is_linkable(session):
        return None
    if (
        not session.q_total
        and not room.shared
        and has_ended(event.start_datetime, event.end_datetime)
    ):
        return None
    if room.cohort_host is not None:
        host = room.cohort_host
        membership = cohort_link(event)
        title = host.cohort.title if membership and membership.cohort_id == host.cohort_id else ""
        return QnaLink(qna_path(host.event), shared=True, cohort_title=title)
    if session.series_id is not None:
        return QnaLink(series_qna_path(session), shared=True)
    return QnaLink(qna_path(event), shared=False)


def _preloaded_standalone_room(event: Event) -> tuple[bool, QnaRoom | None]:
    """The event's Q&A room from its preloaded identity row, without SQL.

    ``events.identity.resolve_public_id`` now selects the cohort link and the
    own Q&A session together with the event row. A standalone occurrence (no
    series, no cohort) whose session row rode that same query resolves here in
    memory: no ``EventCohort`` read, no ``EventQnaSession`` read. An occurrence
    with its own override room (``is_event_override``) resolves to that room
    whatever its series, since the room join prefers the override over every
    shared room. Conditional polls also preload the series room and rule
    out curated hosts before using it. Other shared rooms need the full join.
    """

    cache = event._state.fields_cache
    if "qna_session" in cache:
        own = cache["qna_session"]
        if own is not None and own.is_event_override:
            return True, QnaRoom(own)
    if event.event_series_id is not None:
        series = cache.get("event_series")
        if series is not None and getattr(event, "_qna_has_series_host", None) is False:
            rooms = series._state.fields_cache
            if "qna_session" in rooms:
                shared = rooms["qna_session"]
                return True, QnaRoom(shared) if shared is not None else None
        return False, None
    if "cohort_link" not in cache or cache["cohort_link"] is not None:
        return False, None
    if "qna_session" not in cache:
        return False, None
    own = cache["qna_session"]
    return True, QnaRoom(own) if own is not None else None


def attendee_qna_link(event: Event, *, user: Any = None) -> QnaLink | None:
    """The native link for this occurrence and a viewer entitled to attend it."""
    resolved, room = _preloaded_standalone_room(event)
    if resolved:
        return _attendee_link(event, room, user)
    return _attendee_link(
        event, resolve_qna_room(event, using=router.db_for_read(EventQnaSession)), user
    )


def attendee_qna_links_for(event: Event) -> Callable[[Any], QnaLink | None]:
    """Resolve the room once, then apply access rules to each mail recipient."""
    room = resolve_qna_room(event)
    return lambda user: _attendee_link(event, room, user)


def public_qna_link(event: Event) -> QnaLink | None:
    return attendee_qna_link(event)


def public_qna_links(events: list[Event]) -> dict[int, QnaLink | None]:
    """Batch adapter for the catalogue and Studio listings."""
    rooms = resolve_qna_rooms(events, using=router.db_for_read(EventQnaSession))
    return {event.pk: _attendee_link(event, rooms[event.pk]) for event in events}


def shared_room_redirect(
    event: Event, *, user: Any = None, room: QnaRoom | None = None
) -> str | None:
    """Retain the historical redirect used by curated course Q&A links."""
    if room is None:
        room = resolve_qna_room(event)
    if room is None or room.cohort_host is None or room.cohort_host.event_id == event.pk:
        return None
    link = _attendee_link(event, room, user)
    return link.path if link is not None else None
