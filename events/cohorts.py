"""The course cohort an event belongs to, and the Q&A room its link opens.

An event's cohort is one ``event_registrants.EventCohort`` row.  This module is
the one place that reads it into the shape the public pages and the admin API
use, the one place that writes it, and the one place that decides which
website Q&A room an event's "Q&A" link opens:

* An event linked to a cohort whose Q&A host is set shares that host event's
  room -- every pre-course Q&A, launch stream or workshop of one cohort
  collects its questions in one place.
* Any other event opens its own room, ``/events/<public-id>/<slug>/qna/``.

Q&A rooms are always the website's own (``event_qna``); no external Q&A
service is ever a link target.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from community_base.events.models import Event
from django.db import transaction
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
            current.delete()
            _touch(event)
        return None
    cohort = resolve_cohort(*parse_cohort_ref(ref))
    if current is not None and current.cohort_id == cohort.pk:
        link = current
        flag = link.hosts_cohort_qna if hosts_qna is None else hosts_qna
    else:
        if current is not None:
            current.delete()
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
    _touch(event)
    return link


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
    #: True when the room is the cohort's shared one (hosted by another event or this one).
    shared: bool
    #: The cohort's title when ``shared``; empty otherwise.
    cohort_title: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"path": self.path, "shared": self.shared, "cohort_title": self.cohort_title}


def qna_path(event: Event) -> str:
    return f"/events/{event.public_id}/{event.slug}/qna/"


def qna_room_event(event: Event) -> tuple[Event, EventCohort | None]:
    """The event whose room ``event``'s Q&A link opens, and the cohort link if shared.

    Structural only: it does not check whether that room is open.
    """

    link = cohort_link(event)
    if link is None:
        return event, None
    if link.hosts_cohort_qna:
        return event, link
    host = cohort_qna_host(link.cohort_id)
    if host is None or host.event.public_id is None:
        return event, None
    return host.event, link


def _session(event: Event) -> EventQnaSession | None:
    return EventQnaSession.objects.filter(event_id=event.pk).first()


def public_qna_link(event: Event) -> QnaLink | None:
    """The Q&A link the public event page shows, or ``None`` for no link.

    The shared cohort room wins while it is public (its host event published
    and the room open, or closed with questions to read).  Otherwise the
    event's own room: open while the event is still ahead or under way, and
    after the event only when it holds questions.  A draft or archived room is
    never linked; the room's own page answers 404/410 for those.
    """

    room_event, link = qna_room_event(event)
    return _qna_link_for(event, room_event, link, _session)


def public_qna_links(events: list[Event]) -> dict[int, QnaLink | None]:
    """:func:`public_qna_link` for many events in two statements (intake cc786590).

    The admin event list used to resolve each row's room with its own
    cohort-host and session lookups.  The events should carry
    ``select_related("cohort_link__cohort")`` so the cohort link costs nothing.
    """

    links = {event.pk: cohort_link(event) for event in events}
    host_cohorts = {
        link.cohort_id for link in links.values() if link is not None and not link.hosts_cohort_qna
    }
    hosts: dict[int, EventCohort] = {}
    if host_cohorts:
        for host in (
            EventCohort.objects.select_related("event")
            .filter(cohort_id__in=host_cohorts, hosts_cohort_qna=True)
            .order_by("pk")
        ):
            hosts.setdefault(host.cohort_id, host)
    rooms: dict[int, tuple[Event, EventCohort | None]] = {}
    for event in events:
        link = links[event.pk]
        if link is None:
            rooms[event.pk] = (event, None)
        elif link.hosts_cohort_qna:
            rooms[event.pk] = (event, link)
        else:
            host_link = hosts.get(link.cohort_id)
            if host_link is None or host_link.event.public_id is None:
                rooms[event.pk] = (event, None)
            else:
                rooms[event.pk] = (host_link.event, link)
    wanted = {event.pk for event in events} | {room.pk for room, _ in rooms.values()}
    sessions: dict[int, EventQnaSession] = {}
    if wanted:
        for session in EventQnaSession.objects.filter(event_id__in=wanted).order_by("pk"):
            sessions.setdefault(session.event_id, session)
    return {
        event.pk: _qna_link_for(event, *rooms[event.pk], lambda target: sessions.get(target.pk))
        for event in events
    }


def _qna_link_for(
    event: Event,
    room_event: Event,
    link: EventCohort | None,
    session_of: Callable[[Event], EventQnaSession | None],
) -> QnaLink | None:
    if link is not None and is_published(room_event):
        session = session_of(room_event)
        if session is not None and (
            session.state == EventQnaSession.State.OPEN
            or (session.state == EventQnaSession.State.CLOSED and session.q_total > 0)
        ):
            return QnaLink(qna_path(room_event), shared=True, cohort_title=link.cohort.title)
    if event.public_id is None or not is_published(event):
        return None
    session = session_of(event)
    if session is None:
        return None
    if session.state not in {EventQnaSession.State.OPEN, EventQnaSession.State.CLOSED}:
        return None
    ended = has_ended(event.start_datetime, event.end_datetime)
    if session.q_total > 0 or (session.state == EventQnaSession.State.OPEN and not ended):
        return QnaLink(qna_path(event), shared=False)
    return None


def shared_room_redirect(event: Event) -> str | None:
    """The shared room's path when ``event``'s own Q&A page should send visitors there.

    An event that belongs to a cohort with a public shared room, and is not its
    host, has no room of its own to show: its ``/qna/`` page redirects to the
    shared one, so a link or QR code printed for any event of the cohort lands
    in the same room.
    """

    room_event, link = qna_room_event(event)
    if link is None or room_event.pk == event.pk:
        return None
    target = public_qna_link(event)
    if target is None or not target.shared:
        return None
    return target.path
