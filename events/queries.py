"""Read public event records from the database.

The public event pages read one record shape no matter where the rows live.
Since #412 the rows are ``community_base.events.Event``: identity, schedule and
description are one row, speakers are ``Host`` links resolved to site profile
paths at read time, and the DTC display vocabulary (event type, podcast season
and episode) plus the ordered link list ride in the row's ``tags`` and
``materials`` JSON.  This module is the one place that turns a row into the
record shape the views and templates read.

Only published rows appear (``events.lifecycle.PUBLISHED_STATUSES``): draft,
cancelled and archived rows never do.  Whether a published event is upcoming
or past is derived from its schedule, never from the stored status.  A page
that would have to invent a start time is impossible by construction -- the
shared row cannot exist without one.  An empty database therefore lists no
events, which is a normal state and not a failure.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Iterable
from datetime import datetime
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

from community_base.events.models import (
    VISIBILITY_HIDDEN,
    VISIBILITY_PUBLIC,
    Event,
    EventHost,
    EventSeries,
    Host,
)
from community_base.events.models import EventRegistration as NativeRegistration
from django.db.models import (
    Count,
    Max,
    Prefetch,
    Q,
    Value,
)

from content.models import EventSource
from core.ttl_cache import SharedTTLCache, TieredTTLCache
from event_registrants.models import EventOperatorConfig
from event_registrants.models import EventRegistration as ProviderRegistration

from .cohorts import (
    QnaLink,
    QnaRoom,
    _attendee_link,
    cohort_entry,
    resolve_qna_room,
    resolve_qna_rooms,
)
from .identity import (
    EventIdentityNotFound,
    decode_display_tags,
    decode_event_tags,
)
from .lifecycle import PUBLISHED_STATUSES, has_started, is_published
from .qna_links import is_retired_qna_url
from .sponsors import sponsor_entries, sponsor_links_prefetch


def _operator_config(event: Event) -> EventOperatorConfig | None:
    try:
        return event.operator_config
    except EventOperatorConfig.DoesNotExist:
        return None


def _referral_rule_record(event: Event) -> dict[str, int] | None:
    from .registration_rules import referral_rule

    rule = referral_rule(event)
    if rule is None:
        return None
    return {
        "campaign_id": rule.campaign_id,
        "cohort_id": rule.cohort_id,
        "threshold": rule.threshold,
    }


def series_entry(event: Event) -> dict[str, Any] | None:
    """Public summary of the active EventSeries an event belongs to, or None."""
    series = event.event_series
    if series is None or not series.is_active:
        return None
    return {
        "id": series.pk,
        "slug": series.slug,
        "name": series.name,
        "path": f"/events/series/{series.slug}",
        "position": event.series_position,
        "visibility": series.visibility,
        "is_hidden": series.visibility == VISIBILITY_HIDDEN,
    }


def _qna_using() -> str:
    """The database alias Q&A resolution reads through.

    The admin list serves dozens of polls a day from automation. Use the
    standby on a safe ``GET`` that has not written, and the primary otherwise.
    """

    from django.db import router

    return router.db_for_read(Event)


def _preloaded_standalone_qna_room(event: Event) -> tuple[bool, QnaRoom | None]:
    """Resolve an event's Q&A room from its ``select_related`` cache when possible.

    When ``admin_event_queryset()`` loaded ``qna_session`` (and ``cohort_link``)
    in the main event query, an occurrence with ``is_event_override=True`` or a
    standalone occurrence (no series, no cohort) needs no second query to
    ``event_qna_eventqnasession``.  Returns ``(resolved, room)``.
    """

    cache = event._state.fields_cache
    if "qna_session" not in cache:
        return False, None
    own = cache["qna_session"]
    if own is not None and own.is_event_override:
        return True, QnaRoom(own)
    if event.event_series_id is None and "cohort_link" in cache and cache["cohort_link"] is None:
        return True, QnaRoom(own) if own is not None else None
    return False, None


def admin_qna_link(event: Event) -> QnaLink | None:
    """One event's admin Q&A link, read through :func:`_qna_using`."""

    resolved, room = _preloaded_standalone_qna_room(event)
    if resolved:
        return _attendee_link(event, room)
    return _attendee_link(event, resolve_qna_room(event, using=_qna_using()))


def admin_qna_links(events: Iterable[Event]) -> dict[int, QnaLink | None]:
    """Every event's admin Q&A link in at most one statement, read through :func:`_qna_using`.

    Standalone events and event-override rooms already loaded through
    ``select_related("qna_session", "cohort_link")`` resolve in memory with zero
    extra queries; only events that may inherit a series or cohort room query
    :func:`resolve_qna_rooms` through the read router.
    """

    items = list(events)
    if not items:
        return {}
    rooms: dict[int, QnaRoom | None] = {}
    unresolved: list[Event] = []
    for event in items:
        resolved, room = _preloaded_standalone_qna_room(event)
        if resolved:
            rooms[event.pk] = room
        else:
            unresolved.append(event)
    if unresolved:
        rooms.update(resolve_qna_rooms(unresolved, using=_qna_using()))
    return {event.pk: _attendee_link(event, rooms[event.pk]) for event in items}


def _event_public_path(public_id: int | None, slug: str) -> str:
    return f"/events/{public_id}/{slug}" if public_id is not None else ""


def _record(
    event: Event, speaker_paths: dict[str, str], *, registration_count: int = 0
) -> dict[str, Any]:
    event_type, season, episode = decode_event_tags(event.tags)
    config = _operator_config(event)
    display_tags = decode_display_tags(event.tags)
    banner_object_key = config.banner_object_key if config is not None else ""
    return {
        "identity_id": str(event.content_id),
        "public_id": event.public_id,
        "slug": event.slug,
        "title": event.title,
        "public_path": _event_public_path(event.public_id, event.slug),
        # A manifest-only row has no DTC type yet; the page treats "" as "no
        # type stated" rather than inventing one.
        "type": event_type or "",
        "tags": list(display_tags),
        # The quiet kind line on the page: the type, then any display tags.
        "kind_label": " · ".join(part for part in (event_type or "", *display_tags) if part),
        "starts_at": event.start_datetime.isoformat(),
        "ends_at": event.end_datetime.isoformat() if event.end_datetime is not None else "",
        "season": season,
        "episode": episode,
        "description_html": event.description_html,
        "description_text": event.description,
        "registration_count": registration_count,
        # Where it happens: a Zoom event with a meeting configured.  The join
        # URL itself never enters this record -- the event page hands it only
        # to a viewer holding a confirmed seat.
        "online_on_zoom": event.platform == "zoom" and bool(event.zoom_join_url),
        # The public place the event happens: a stream URL or a venue.  Empty
        # here means none was named; the page then shows the site's default
        # stream URL (``events.stream_location``), read per render so a
        # settings change never waits on this cached record.
        "platform": event.platform,
        "location": event.location,
        "has_uploaded_banner": bool(banner_object_key),
        "banner_object_key": banner_object_key,
        "collect_company": bool(config is not None and config.collect_company),
        "sponsor_sharing_enabled": bool(config is not None and config.sponsor_sharing_enabled),
        "sponsor_name": config.sponsor_name if config is not None else "",
        # The referral registration rule (``events.registration_rules``):
        # ``{"campaign_id", "cohort_id", "threshold"}``, or ``None`` when anyone may register.
        "referral_rule": _referral_rule_record(event),
        # A sponsored event's directory sponsors: name, logo URL, link.
        "sponsors": sponsor_entries(event),
        # The course cohort the event is part of (``events.cohorts``): the
        # chip on the card and the page links its public cohort page.
        "cohort": cohort_entry(event),
        # The EventSeries the event belongs to (``community_base.events.EventSeries``).
        "series": series_entry(event),
        "speakers": [
            {
                "key": link.host.external_ref,
                "name": link.host.name,
                "host_id": link.host_id,
                "public_path": speaker_paths.get(link.host.external_ref, "")
                if link.host.external_ref
                else "",
            }
            for link in event.event_host_links.all()
        ],
        "links": [
            {"label": entry.get("label", ""), "url": entry.get("url", "")}
            for entry in (event.materials or [])
            if isinstance(entry, dict)
            and not _is_registration_provider(entry.get("url", ""))
            and not is_retired_qna_url(entry.get("url", ""))
        ],
        # Where this event came from.  Provenance belongs to the identity, and
        # the reviewed tuple the imports resolve by lives on the site-owned
        # ``content.EventSource`` row.
        "provenance": _provenance(event),
    }


def speaker_titles_by_id(host_ids: Iterable[int]) -> dict[int, str]:
    # Read titles separately from the cached public event records. A title-only
    # write leaves the updated_at stamp used by that cache unchanged.
    return dict(Host.objects.filter(pk__in=host_ids).values_list("pk", "title"))


def speaker_titles_by_short(shorts: Iterable[str]) -> dict[str, str]:
    keys = {short for short in shorts if short}
    hosts = Host.objects.filter(Q(external_ref__in=keys) | Q(slug__in=keys)).values_list(
        "external_ref", "slug", "title"
    )
    external_titles: dict[str, str] = {}
    slug_titles: dict[str, str] = {}
    for external_ref, slug, title in hosts:
        if external_ref in keys:
            external_titles.setdefault(external_ref, title)
        if slug in keys:
            slug_titles[slug] = title
    return slug_titles | external_titles


def _is_registration_provider(url: object) -> bool:
    """Whether ``url`` points at a third-party registration provider.

    Registration happens on the event page itself, so a public page never links
    out to Luma or Eventbrite (any Eventbrite country domain).
    """

    host = (urlsplit(str(url or "")).hostname or "").lower()
    labels = host.split(".")
    return (
        host in {"luma.com", "lu.ma"}
        or host.endswith((".luma.com", ".lu.ma"))
        or ("eventbrite" in labels[:-1])
    )


def _provenance(event: Event) -> dict[str, Any]:
    try:
        source = event.source_identity
    except EventSource.DoesNotExist:
        source = None
    return {
        "repository": source.repository if source else (event.source_repo or ""),
        "revision": source.revision if source else (event.source_commit or ""),
        "source_key": source.source_key if source else "",
        "source_path": source.source_path if source else (event.source_path or ""),
        "checksum": source.source_checksum if source else "",
    }


#: Provider registration rows a public count includes, by provider.
ELIGIBLE_PROVIDER_STATUSES = Q(provider="luma", status="approved") | Q(
    provider="eventbrite", status="attending"
)

#: Native (site-owned) registration statuses a public count includes.
#: The number means "people who registered", so a confirmed registration
#: keeps counting once the event marks it attended or no-show (marking
#: no-shows must not lower it).  ``pending_verification`` has not confirmed an
#: address yet, and cancelled and expired rows are no longer registrations.
COUNTED_NATIVE_STATUSES = ("confirmed", "attended", "no_show")


def _registration_counts_by_event_id(event_ids: Iterable[Any]) -> dict[Any, int]:
    """The distinct people registered per event, using flat indexed queries.

    Replaces correlated ``Exists`` subqueries that triggered PostgreSQL LLVM JIT
    and full sequential scans across the registrant tables:

    * eligible provider rows (``event_registrants.EventRegistration``), grouped
      by ``event_id`` in one query;
    * native rows (``community_base.events.EventRegistration``) with a counted
      status (confirmed, attended, no-show), fetched as lightweight keys;
    * one targeted provider-overlap lookup scoped to the events and
      emails/accounts that actually appear in those native rows, deduplicating
      in Python.
    """

    ids = list(event_ids)
    if not ids:
        return {}
    provider_rows = ProviderRegistration.objects.filter(ELIGIBLE_PROVIDER_STATUSES)
    counts: dict[Any, int] = {
        row["event_id"]: int(row["total"])
        for row in provider_rows.filter(event_id__in=ids)
        .order_by()
        .values("event_id")
        .annotate(total=Count("*"))
    }
    native_rows = list(
        NativeRegistration.objects.filter(
            event_id__in=ids,
            status__in=COUNTED_NATIVE_STATUSES,
        )
        .order_by()
        .values_list("event_id", "normalized_email", "user_id")
    )
    if not native_rows:
        return counts

    # An event with no eligible provider rows cannot have any duplicates.
    # Skip its emails and user IDs before building the overlap query.
    overlap_candidates = [row for row in native_rows if row[0] in counts]
    native_event_ids = {event_id for event_id, _, _ in overlap_candidates}
    emails = {email for _, email, _ in overlap_candidates if email}
    user_ids = {uid for _, _, uid in overlap_candidates if uid is not None}

    provider_emails: set[tuple[Any, str]] = set()
    provider_users: set[tuple[Any, Any]] = set()
    if emails or user_ids:
        match_q = Q()
        if emails:
            match_q |= Q(identity__normalized_email__in=emails)
            match_q |= Q(identity__account__identity__normalized_email__in=emails)
        if user_ids:
            match_q |= Q(identity__account_id__in=user_ids)
        for event_id, id_email, acct_email, acct_id in (
            provider_rows.filter(event_id__in=native_event_ids)
            .filter(match_q)
            .order_by()
            .values_list(
                "event_id",
                "identity__normalized_email",
                "identity__account__identity__normalized_email",
                "identity__account_id",
            )
        ):
            if id_email:
                provider_emails.add((event_id, id_email))
            if acct_email:
                provider_emails.add((event_id, acct_email))
            if acct_id is not None:
                provider_users.add((event_id, acct_id))

    for event_id, norm_email, user_id in native_rows:
        if (norm_email and (event_id, norm_email) in provider_emails) or (
            user_id is not None and (event_id, user_id) in provider_users
        ):
            continue
        counts[event_id] = counts.get(event_id, 0) + 1
    return counts


def _records_for_events(events: Iterable[Event]) -> tuple[dict[str, Any], ...]:
    event_list = list(events)
    if not event_list:
        return ()
    counts = _registration_counts_by_event_id([event.pk for event in event_list])
    paths = _speaker_paths()
    return tuple(
        _record(event, paths, registration_count=counts.get(event.pk, 0)) for event in event_list
    )


def _speaker_paths() -> dict[str, str]:
    from content.catalogue import person_paths_by_slug
    from core.request_cache import memoized

    # Build the whole people index once per event batch and reuse it across
    # the batch readers that run within the same request.
    return memoized("events.queries.speaker_paths", person_paths_by_slug)


def _published() -> Any:
    return (
        Event.objects.filter(status__in=PUBLISHED_STATUSES)
        .select_related(
            "source_identity",
            "operator_config",
            "cohort_link__cohort__course",
            "event_series",
        )
        .only(
            "content_id",
            "public_id",
            "slug",
            "title",
            "tags",
            "start_datetime",
            "end_datetime",
            "description_html",
            "description",
            "platform",
            "zoom_join_url",
            "location",
            "materials",
            "source_repo",
            "source_commit",
            "source_path",
            "series_position",
            "source_identity__repository",
            "source_identity__revision",
            "source_identity__source_key",
            "source_identity__source_path",
            "source_identity__source_checksum",
            "operator_config__banner_object_key",
            "operator_config__collect_company",
            "operator_config__sponsor_sharing_enabled",
            "operator_config__sponsor_name",
            "operator_config__registration_rule",
            "operator_config__referral_campaign_id",
            "operator_config__referral_cohort_id",
            "operator_config__referral_threshold",
            "cohort_link__hosts_cohort_qna",
            "cohort_link__cohort__identifier",
            "cohort_link__cohort__title",
            "cohort_link__cohort__course__slug",
            "event_series__is_active",
            "event_series__slug",
            "event_series__name",
            "event_series__visibility",
        )
        .prefetch_related(
            Prefetch(
                "event_host_links",
                queryset=(
                    EventHost.objects.exclude(role="host")
                    .select_related("host")
                    .only("event_id", "host__external_ref", "host__name")
                    .order_by("position", "pk")
                ),
            ),
            sponsor_links_prefetch(),
        )
    )


def published_event_records() -> tuple[dict[str, Any], ...]:
    """Every published event, newest first, as the record the pages read.

    Within one request the records are read once: hub, detail and member-home
    surfaces all fan out through here (directly and via
    :func:`content.event_content.event_groups`), and the per-request memo
    (``core.request_cache``) collapses those repeats.  The stamp-keyed
    ``lru_cache`` below stays the cross-request authority, so a write still
    rebuilds on the next request.  Outside a request every call reads live.
    """

    from core.request_cache import memoized

    return memoized(
        "events.queries.published_event_records",
        lambda: _cached_published_records(_published_records_stamp()),
    )


def _stamp_query(model: Any, field: str) -> Any:
    """``COUNT(*), MAX(field)`` over the whole table, as a one-row queryset.

    Grouped by nothing (a constant contributes no ``GROUP BY`` column), so the
    compiled SQL is a single aggregate row that :func:`_combined_stamps` can
    cross-join with the others.
    """

    return (
        model.objects.order_by()
        .annotate(_stamp_all=Value(1))
        .values("_stamp_all")
        .annotate(total=Count("*"), latest=Max(field))
        .values("total", "latest")
    )


def _event_stamp_query() -> Any:
    """The ``Event`` stamp row, joined with sponsor links, their directory rows and cohort links."""

    return (
        Event.objects.order_by()
        .annotate(_stamp_all=Value(1))
        .values("_stamp_all")
        .annotate(
            total=Count("id", distinct=True),
            latest=Max("updated_at"),
            links=Count("event_sponsors", distinct=True),
            link_latest=Max("event_sponsors__created_at"),
            sponsor_latest=Max("event_sponsors__sponsor__updated_at"),
            cohort_links=Count("cohort_link", distinct=True),
            cohort_latest=Max("cohort_link__updated_at"),
            series_count=Count("event_series", distinct=True),
            series_latest=Max("event_series__updated_at"),
        )
        .values(
            "total",
            "latest",
            "links",
            "link_latest",
            "sponsor_latest",
            "cohort_links",
            "cohort_latest",
            "series_count",
            "series_latest",
        )
    )


def _text(value: Any) -> str:
    """A stamp part as text; ``MAX`` over no rows is ``NULL``, an empty part."""

    return "" if value is None else str(value)


def _combined_stamps(queries: Iterable[Any]) -> list[tuple[Any, ...]]:
    """Run several one-row aggregate querysets as ONE statement, one row each.

    Each stamp aggregate executes in 1-12 ms on the production standby but costs
    15-30 ms wall time, nearly all of it the round trip; seven of them in a row
    put 100-200 ms on every render that recomputed the stamp (intake 81894e85).
    Cross-joining the one-row derived tables returns every row in one round
    trip, with the same SQL each aggregate ran alone.  A database failure raises,
    so an outage can never enter the cache disguised as an empty catalogue.
    """

    from django.db import connections, router

    queries = list(queries)
    alias = router.db_for_read(Event)
    connection = connections[alias]
    parts: list[str] = []
    params: list[Any] = []
    widths: list[int] = []
    for index, query in enumerate(queries):
        sql, query_params = query.query.get_compiler(using=alias).as_sql()
        parts.append(f"({sql}) {connection.ops.quote_name(f'stamp_{index}')}")
        params.extend(query_params)
        widths.append(len(query.query.values_select) + len(query.query.annotation_select))
    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM " + " CROSS JOIN ".join(parts), params)
        row = cursor.fetchone()
    if row is None:  # pragma: no cover - an aggregate without GROUP BY is one row
        raise RuntimeError("stamp aggregate returned no row")
    rows: list[tuple[Any, ...]] = []
    offset = 0
    for width in widths:
        rows.append(tuple(row[offset : offset + width]))
        offset += width
    if offset != len(row):  # pragma: no cover - guards the column bookkeeping
        raise RuntimeError("stamp aggregate column count mismatch")
    return rows


def _stamp_from_row(row: tuple[Any, ...]) -> tuple[int, str]:
    total, latest = row
    return (int(total or 0), _text(latest))


def _event_stamp_from_row(row: tuple[Any, ...]) -> tuple[int, str]:
    (
        total,
        latest,
        links,
        link_latest,
        sponsor_latest,
        cohort_links,
        cohort_latest,
        series_count,
        series_latest,
    ) = row
    return (
        int(total or 0),
        f"{_text(latest)}|{links}|{_text(link_latest)}"
        f"|{_text(sponsor_latest)}|{cohort_links}|{_text(cohort_latest)}"
        f"|{series_count}|{_text(series_latest)}",
    )


def _stamp(model: Any, field: str) -> tuple[int, str]:
    """A cheap stamp that moves whenever the table's rows could have."""

    return _stamp_from_row(_combined_stamps([_stamp_query(model, field)])[0])


def _event_stamp() -> tuple[int, str]:
    """The ``Event`` stamp, joined with the sponsor links, their directory rows and cohort links."""

    return _event_stamp_from_row(_combined_stamps([_event_stamp_query()])[0])


# Shared across workers (intake 81894e85): seven aggregates, the slowest one
# 27-37 ms on the production standby, were re-read by every worker on its own
# five-second clock and so landed on most live event renders.
_PUBLISHED_RECORDS_STAMP_CACHE: TieredTTLCache[str, tuple[tuple[int, str], ...]] = TieredTTLCache(
    "event-published-records-stamp",
    invalidated_by_labels=frozenset({"courses.course"}),
    invalidated_by_apps=frozenset(
        {
            "cb_events",
            "events",
            "event_registrants",
            "content",
            "cb_content_sync",
        }
    ),
)


def _published_records_stamp() -> tuple[tuple[int, str], ...]:
    """The exact cache key for :func:`published_event_records`.

    Every table a record is derived from contributes its stamp, so a warmed
    answer cannot outlive the rows it was read from:

    * ``Event``/``Host`` carry ``updated_at`` and the content import saves the
      event row (bumping it) whenever it applies new copy, a new schedule or
      new speakers, while a host row is minted once and never renamed by a
      later import.
    * ``EventHost`` link rows carry no timestamp of their own and are only
      ever rewritten by the import above, so their count and newest id join
      the event stamp rather than standing alone.
    * Registration counts are annotated from the imported provider rows
      (``event_registrants``) and the native rows the site's own register
      form writes (``community_base.events``), so both join in too.
    * Sponsors are ``EventSponsor`` link rows (replaced wholesale, so a new
      ``created_at`` marks every change) read through the directory's
      ``Sponsor`` rows, whose name or logo may change on their own; both ride
      in the event stamp's one aggregate (:func:`_event_stamp`), so they cost
      no extra round trip.
    * Provenance is read off the site-owned ``EventSource`` row, and a
      speaker's profile path is resolved against the synced people catalogue
      at record time, so both stamps join as well.
    """

    from content.catalogue import PEOPLE_SOURCE_SLUG, synced_stamp
    from core.request_cache import memoized

    def read() -> tuple[tuple[int, str], ...]:
        # One round trip for the six table stamps (see ``_combined_stamps``).
        event_row, *table_rows = _combined_stamps(
            [
                _event_stamp_query(),
                _stamp_query(Host, "updated_at"),
                _stamp_query(EventHost, "id"),
                _stamp_query(ProviderRegistration, "updated_at"),
                _stamp_query(NativeRegistration, "updated_at"),
                _stamp_query(EventSource, "updated_at"),
            ]
        )
        return (
            _event_stamp_from_row(event_row),
            *(_stamp_from_row(row) for row in table_rows),
            synced_stamp(PEOPLE_SOURCE_SLUG),
        )

    # The aggregates run at most once per request and are guarded across requests
    # by a short monotonic TTL with write invalidation; the stamp-keyed
    # ``lru_cache`` on the records stays the authority.
    return memoized(
        "events.queries.published_records_stamp",
        lambda: _PUBLISHED_RECORDS_STAMP_CACHE.get_or_compute("published", read),
    )


#: Positions of the two registration tables in :func:`_published_records_stamp`.
_REGISTRATION_STAMP_POSITIONS = (3, 4)


@lru_cache(maxsize=8)
def _cached_base_records(
    stamp: tuple[tuple[int, str], ...],
) -> tuple[tuple[Any, dict[str, Any]], ...]:
    """Every published event as ``(pk, record)`` with a zero registration count.

    Bound to the stamp of the tables the records derive from *except* the
    registration tables: a registration anywhere used to move the whole stamp
    and rebuild every record (hosts, sponsors, cohort links, one prefetch each)
    in every worker just to refresh a number.  The counts are layered on in
    :func:`_cached_published_records`.
    """

    del stamp
    events = list(_published().order_by("-start_datetime", "pk"))
    paths = _speaker_paths() if events else {}
    return tuple((event.pk, _record(event, paths)) for event in events)


@lru_cache(maxsize=8)
def _cached_registration_counts(
    base_stamp: tuple[tuple[int, str], ...],
    registration_stamp: tuple[tuple[int, str], ...],
) -> dict[Any, int]:
    """The registration count per event pk, for exactly one pair of stamps."""

    # The answer is a function of exactly these stamps, so one worker computes
    # it for every worker on both replicas (intake 81894e85: each registration
    # anywhere used to make every worker re-read all counted registration rows,
    # ~60 ms CPU plus a 50-100 ms query, on its next event render).
    return _REGISTRATION_COUNTS_SHARED.get_or_compute(
        (base_stamp, registration_stamp),
        lambda: _registration_counts_by_event_id(
            [pk for pk, _ in _cached_base_records(base_stamp)]
        ),
    )


#: Keyed by the exact stamps the counts were read under, so it needs no
#: invalidation; the TTL only bounds how long an unused pair stays in Redis.
_REGISTRATION_COUNTS_SHARED: SharedTTLCache[
    tuple[tuple[tuple[int, str], ...], tuple[tuple[int, str], ...]], dict[Any, int]
] = SharedTTLCache("event-registration-counts", ttl_seconds=600.0)


class _PublishedRecords:
    """The published event records for exactly one stamp, newest first.

    A write to any table the records derive from moves the stamp and the next
    read rebuilds only the part that changed: event-side writes rebuild the
    records, a registration only recounts.  A zero-count stamp is an empty
    table -- an empty event catalogue, not a failure -- and caches as such.
    """

    def __init__(self) -> None:
        self._merged: (
            tuple[
                tuple[tuple[Any, dict[str, Any]], ...],
                dict[Any, int],
                tuple[dict[str, Any], ...],
            ]
            | None
        ) = None

    def __call__(self, stamp: tuple[tuple[int, str], ...]) -> tuple[dict[str, Any], ...]:
        base_stamp = tuple(
            part for index, part in enumerate(stamp) if index not in _REGISTRATION_STAMP_POSITIONS
        )
        registration_stamp = tuple(stamp[index] for index in _REGISTRATION_STAMP_POSITIONS)
        base = _cached_base_records(base_stamp)
        if not base:
            return ()
        counts = _cached_registration_counts(base_stamp, registration_stamp)
        cached = self._merged
        if cached is not None and cached[0] is base and cached[1] is counts:
            return cached[2]
        merged = tuple({**record, "registration_count": counts.get(pk, 0)} for pk, record in base)
        self._merged = (base, counts, merged)
        return merged

    def cache_clear(self) -> None:
        self._merged = None
        _cached_base_records.cache_clear()
        _cached_registration_counts.cache_clear()
        invalidate_event_record_caches()


_cached_published_records = _PublishedRecords()

_SHORT_CACHE_TTL_SECONDS = 30.0
_short_cache_lock = threading.Lock()
#: Seconds one worker's read of the upcoming rows serves every worker when no
#: listed model is written.  The member home shows this strip on every
#: signed-in ``GET /``; kept per process for 30 s and keyed by the minute, it
#: was re-read (events, hosts, sponsors, counts: ~6 statements) on nearly every
#: such request, cache hit or not (intake 3d5da444: 8 statements on a warm
#: member home).  Event and registration writes bump the shared generation at
#: once (model signals, ``invalidate_event_record_caches``), so this TTL only
#: bounds a write that sends no signal.
UPCOMING_SHARED_TTL_SECONDS = 15 * 60
_UPCOMING_RECORDS_CACHE: TieredTTLCache[str, tuple[dict[str, Any], ...]] = TieredTTLCache(
    "event-upcoming-records",
    shared_ttl_seconds=UPCOMING_SHARED_TTL_SECONDS,
    # Not ``courses.course``: the strip shows title, link and time only, and a
    # cohort write must not cost every member's home a re-read.
    invalidated_by_apps=frozenset(
        {
            "cb_events",
            "events",
            "event_registrants",
            "content",
            "cb_content_sync",
        }
    ),
)
_UPCOMING_LINKS_CACHE: TieredTTLCache[
    str, tuple[tuple[datetime, str, uuid.UUID | None, int | None, str], ...]
] = TieredTTLCache(
    "event-upcoming-links",
    shared_ttl_seconds=UPCOMING_SHARED_TTL_SECONDS,
    invalidated_by_labels=frozenset({Event._meta.label_lower, EventSeries._meta.label_lower}),
)
_by_path_cache: dict[
    tuple[frozenset[int], frozenset[uuid.UUID]], tuple[float, dict[str, dict[str, Any]]]
] = {}


def invalidate_event_record_caches(*_args: Any, **kwargs: Any) -> None:
    """Clear the short-TTL caches for upcoming and path-indexed event records."""

    with _short_cache_lock:
        _by_path_cache.clear()
    # ``core.apps`` already invalidates ``_UPCOMING_RECORDS_CACHE`` for models
    # in its ``invalidated_by_apps`` set on ``post_save``/``post_delete``; skip
    # the duplicate shared-cache write when called from those signals.
    sender = kwargs.get("sender")
    if sender is None or not _UPCOMING_RECORDS_CACHE.matches_model(sender):
        _UPCOMING_RECORDS_CACHE.invalidate_for_write()


def invalidate_event_record_caches_on_commit() -> None:
    """Clear local event record caches and bump shared generations in one batch on commit."""

    from django.db import transaction

    with _short_cache_lock:
        _by_path_cache.clear()
    _PUBLISHED_RECORDS_STAMP_CACHE.clear()
    _UPCOMING_RECORDS_CACHE.clear()

    def _bump_shared() -> None:
        from core.ttl_cache import _SHARED_GENERATION_TIMEOUT, SharedTTLCache

        keys = {
            _PUBLISHED_RECORDS_STAMP_CACHE._shared._generation_key(): uuid.uuid4().hex,
            _UPCOMING_RECORDS_CACHE._shared._generation_key(): uuid.uuid4().hex,
        }
        backend = SharedTTLCache._backend()
        write = getattr(backend, "set_many_pickled", None)
        if callable(write):
            import pickle as _pickle

            write(
                {
                    key: (
                        _pickle.dumps(value, _pickle.HIGHEST_PROTOCOL),
                        _SHARED_GENERATION_TIMEOUT,
                    )
                    for key, value in keys.items()
                }
            )
        else:
            backend.set_many(keys, _SHARED_GENERATION_TIMEOUT)

    transaction.on_commit(_bump_shared)


def upcoming_event_records(now: datetime) -> tuple[dict[str, Any], ...]:
    """The published events that have not started at ``now``, read on their own.

    A surface that lists only what is coming next (the member home's
    "Upcoming events") must not pay for the whole archive.  The full
    :func:`published_event_records` read is cached against a stamp over every
    registration table, so each new registration anywhere moves the stamp and
    the next signed-in request rebuilt hundreds of past records to show three
    future ones.  This reads the few rows at or after ``now`` (the
    ``events.lifecycle.has_started`` boundary: the exact start still counts as
    upcoming) in the same record shape, soonest first, cached with a short TTL
    and invalidated on event/registration writes.  The rows are shared by
    every worker (``_UPCOMING_RECORDS_CACHE``) and keyed by the hour.
    """

    # The rows from the start of the hour serve every request in it; the
    # filter below drops the ones that have started by ``now``.
    bucket = now.replace(minute=0, second=0, microsecond=0)
    records = _UPCOMING_RECORDS_CACHE.get_or_compute(
        bucket.isoformat(),
        lambda: _records_for_events(
            _published().filter(start_datetime__gte=bucket).order_by("start_datetime", "pk")
        ),
    )
    return tuple(record for record in records if datetime.fromisoformat(record["starts_at"]) >= now)


def upcoming_links_bucket(now: datetime) -> datetime:
    """UTC day bucket for ``_UPCOMING_LINKS_CACHE`` (exact ``now`` filters at read time)."""

    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def upcoming_event_links(now: datetime, limit: int) -> tuple[dict[str, str], ...]:
    """Public title, link and start time for the member home's upcoming strip."""

    bucket = upcoming_links_bucket(now)

    def load():
        # A hidden series takes its events out of the public lists while active.
        rows = (
            Event.objects.filter(status__in=PUBLISHED_STATUSES, start_datetime__gte=bucket)
            .exclude(event_series__is_active=True, event_series__visibility=VISIBILITY_HIDDEN)
            .order_by()
            .values_list("start_datetime", "title", "content_id", "public_id", "slug")
        )
        return tuple(sorted(rows, key=lambda row: (row[0], row[1].casefold(), str(row[2]))))

    records = _UPCOMING_LINKS_CACHE.get_or_compute(bucket.isoformat(), load)
    return tuple(
        {
            "title": title,
            "public_path": _event_public_path(public_id, slug),
            "starts_at": start.isoformat(),
        }
        for start, title, _, public_id, slug in records
        if not has_started(start, now)
    )[:limit]


def published_event_record(event_id: uuid.UUID | str) -> dict[str, Any] | None:
    """One published event's record, or ``None`` when it publishes none."""

    from core.request_cache import current_memo

    if current_memo() is not None:
        # Inside a request the full published set is already memoized above
        # (every detail page reads it first through ``event_groups``), so a
        # second filtered table scan with the same annotation and prefetches
        # would only re-read the same rows.  The lookup is over the same
        # public-status set the filtered query would return.
        wanted = str(event_id)
        return next(
            (record for record in published_event_records() if record.get("identity_id") == wanted),
            None,
        )
    event = _published().filter(content_id=event_id).first()
    if event is None:
        return None
    return _records_for_events((event,))[0]


def published_event_registration_count(event: Event) -> int:
    """Return the fresh distinct registration count for a single published Event."""

    if not is_published(event):
        raise EventIdentityNotFound("event_content_unavailable")
    return _registration_counts_by_event_id((event.pk,)).get(event.pk, 0)


def event_public_record(event: Event) -> dict[str, Any]:
    """Return the public record for an Event, read from its own row.

    An event row always carries its schedule, so unlike the split identity /
    content rows this replaces, a resolved identity always publishes.  A row
    whose status is not public raises, keeping the "404 rather than a guess"
    contract the former content-less identity had.
    """

    if not is_published(event):
        raise EventIdentityNotFound("event_content_unavailable")
    record = published_event_record(event.content_id)
    if record is None:
        raise EventIdentityNotFound("event_content_unavailable")
    return record


def published_event_records_by_path(paths: Iterable[str]) -> dict[str, dict[str, Any]]:
    """The published records these public paths address, keyed by the path given.

    An event answers to two paths: the canonical ``/events/<public id>/<slug>``
    it carries, and ``/events/<identity uuid>/<slug>``, which is what the
    catalogue's own cross-references were written with.  A caller holding a
    mixture of both should not have to know which it has, so both forms are
    resolved here, and a path this database publishes nothing for is simply
    absent from the result.
    """

    public_ids: set[int] = set()
    identity_ids: set[uuid.UUID] = set()
    for path in paths:
        parts = path.split("/")
        if len(parts) < 3 or parts[1] != "events":
            continue
        token = parts[2]
        if token.isdigit():
            public_ids.add(int(token))
            continue
        try:
            identity_ids.add(uuid.UUID(token))
        except ValueError:
            continue
    if not public_ids and not identity_ids:
        return {}

    cache_key = (frozenset(public_ids), frozenset(identity_ids))
    monotonic_now = time.monotonic()
    with _short_cache_lock:
        cached = _by_path_cache.get(cache_key)
        if cached is not None and monotonic_now < cached[0]:
            return dict(cached[1])

    resolved: dict[str, dict[str, Any]] = {}
    for record in _records_for_events(
        _published().filter(Q(public_id__in=public_ids) | Q(content_id__in=identity_ids))
    ):
        resolved[record["public_path"]] = record
        resolved[f"/events/{record['identity_id']}/{record['slug']}"] = record
    with _short_cache_lock:
        if len(_by_path_cache) >= 64:
            _by_path_cache.clear()
        _by_path_cache[cache_key] = (time.monotonic() + _SHORT_CACHE_TTL_SECONDS, resolved)
    return dict(resolved)


def event_series_public_detail(
    slug: str,
) -> tuple[EventSeries, tuple[dict[str, Any], ...]] | None:
    """Return ``(series, records)`` for a publicly reachable active series, or ``None``.

    An active public series accepts standing signup even before its first
    session is published. An inactive or empty hidden series returns ``None``.
    A hidden series with published events still works by direct link and the
    page is marked ``noindex``.

    Reads only this series' rows in the shared record shape (never the whole
    published catalogue): a cold ``GET /events/series/<slug>`` used to rebuild
    every published event to keep a few (prod 14 Dec 2026: p95 2.4 s, 12
    statements, 0.4-2 s of CPU on shared-cache misses).
    """

    series = EventSeries.objects.filter(slug=slug, is_active=True).first()
    if series is None:
        return None
    records = _records_for_events(_published().filter(event_series=series))
    if not records and series.is_hidden:
        return None
    # Sort chronologically (oldest first) for the series schedule, breaking ties
    # by series_position then public_id.
    ordered = tuple(
        sorted(
            records,
            key=lambda item: (
                item["starts_at"],
                item["series"]["position"] if item["series"]["position"] is not None else 10**9,
                item.get("public_id") or 0,
            ),
        )
    )
    return series, ordered


def public_event_series_for_sitemap() -> tuple[tuple[str, str], ...]:
    """``(public_path, lastmod_iso_date)`` for every indexable public EventSeries.

    Only active, ``visibility='public'`` series with at least one published
    event enter the sitemap; hidden (noindex), inactive, and empty series stay out.
    """

    latest_by_series: dict[str, str] = {}
    for record in published_event_records():
        series = record.get("series")
        if not series or series.get("visibility") != VISIBILITY_PUBLIC:
            continue
        path = str(series["path"])
        day = str(record.get("starts_at") or "")[:10]
        prev = latest_by_series.get(path, "")
        if day > prev:
            latest_by_series[path] = day
    return tuple(sorted(latest_by_series.items()))


def _coerce_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            from datetime import UTC

            return value.replace(tzinfo=UTC)
        return value
    from datetime import UTC

    from django.utils.dateparse import parse_datetime

    parsed = parse_datetime(str(value))
    if parsed is None:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def _coerce_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        import json

        return json.loads(value)
    return value


def _coerce_uuid_str(value: Any) -> str:
    if not value:
        return ""
    if isinstance(value, uuid.UUID):
        return str(value)
    return str(uuid.UUID(str(value)))


def _qna_room_linkable(state: str | None, q_total: int | None) -> bool:
    return state == "open" or (state == "closed" and int(q_total or 0) > 0)


def _resolve_admin_list_qna(
    *,
    public_id: int | None,
    slug: str,
    status: str,
    required_level: Any,
    start_dt: datetime | None,
    end_dt: datetime | None,
    series_id: int | None,
    series_required_level: Any,
    own_qna_id: int | None,
    own_qna_state: str | None,
    own_qna_q_total: int | None,
    own_qna_override: bool,
    series_qna_id: int | None,
    series_qna_state: str | None,
    series_qna_q_total: int | None,
    curated_series_hosts: list[dict[str, Any]],
    curated_cohort_hosts: list[dict[str, Any]],
    origin_base: str,
    now: datetime,
) -> tuple[str, bool]:
    from community_base.kernel.access import can_access

    from .lifecycle import has_ended

    if (
        public_id is None
        or status not in PUBLISHED_STATUSES
        or not can_access(None, required_level)
        or (series_id is not None and not can_access(None, series_required_level))
    ):
        return "", False

    room_state: str | None = None
    room_q_total: int = 0
    shared = False
    path = ""

    if own_qna_id is not None and own_qna_override:
        room_state = own_qna_state
        room_q_total = int(own_qna_q_total or 0)
        shared = False
        path = f"/events/{public_id}/{slug}/qna/"
    elif series_id is not None:
        chosen_host: dict[str, Any] | None = None
        for host in curated_series_hosts:
            h_pub = host.get("public_id")
            h_status = host.get("status")
            h_level = host.get("required_level")
            if (
                h_pub is not None
                and h_status in PUBLISHED_STATUSES
                and (can_access(None, h_level) or h_level == series_required_level)
            ):
                chosen_host = host
                break
        if chosen_host is not None:
            room_state = chosen_host.get("state")
            room_q_total = int(chosen_host.get("q_total") or 0)
            shared = True
            path = f"/events/{chosen_host['public_id']}/{chosen_host['slug']}/qna/"
        elif series_qna_id is not None:
            room_state = series_qna_state
            room_q_total = int(series_qna_q_total or 0)
            shared = True
            path = f"/events/series/qna/{series_qna_id}/"
    else:
        chosen_host = None
        for host in curated_cohort_hosts:
            h_pub = host.get("public_id")
            h_status = host.get("status")
            h_level = host.get("required_level")
            h_series_id = host.get("event_series_id")
            h_series_level = host.get("series_required_level")
            if (
                h_pub is not None
                and h_status in PUBLISHED_STATUSES
                and can_access(None, h_level)
                and (h_series_id is None or can_access(None, h_series_level))
                and _qna_room_linkable(host.get("state"), host.get("q_total"))
            ):
                chosen_host = host
                break
        if chosen_host is not None:
            room_state = chosen_host.get("state")
            room_q_total = int(chosen_host.get("q_total") or 0)
            shared = True
            path = f"/events/{chosen_host['public_id']}/{chosen_host['slug']}/qna/"
        elif own_qna_id is not None:
            room_state = own_qna_state
            room_q_total = int(own_qna_q_total or 0)
            shared = False
            path = f"/events/{public_id}/{slug}/qna/"

    if not path or not _qna_room_linkable(room_state, room_q_total):
        return "", False
    if (
        not room_q_total
        and not shared
        and start_dt is not None
        and has_ended(start_dt, end_dt, now)
    ):
        return "", False
    return f"{origin_base}{path}", shared


def admin_event_list(payload: Any = None) -> dict[str, Any]:
    """Operator event list in one read-router SQL statement with direct dict serialization.

    Replaces the multi-statement ORM list (events + EventHost prefetch +
    EventSponsor query + EventQnaSession query + ~180 model hydrations per
    20-row page) with one CTE-scoped read that fetches speakers, sponsors, and
    Q&A candidates as JSON arrays on both PostgreSQL and SQLite.
    """

    from django.db import connections, router
    from django.utils import timezone
    from django.utils.text import slugify

    from content.catalogue import PEOPLE_KIND, PEOPLE_SOURCE_SLUG
    from core.models import Sponsor
    from core.runtime_config import get_str_setting
    from core.sponsors import SPONSOR_PLACEMENT_PUBLIC_DIRECTORY
    from event_registrants.models import RegistrationRule
    from events import admin_services

    from .lifecycle import PAST, UPCOMING, status_q, time_status

    params = dict(payload or {})
    limit = admin_services._list_limit(params.get("limit"))
    now = timezone.now()

    alias = router.db_for_read(Event)
    qs = Event.objects.using(alias).order_by("-start_datetime", "pk")
    status = str(params.get("status") or "").strip()
    if status:
        try:
            qs = qs.filter(status_q(status, now))
        except ValueError as exc:
            raise admin_services.EventAdminError(f"Unknown event status '{status}'.") from exc
    upcoming = str(params.get("upcoming") or "").lower() in {"1", "true", "yes"}
    if upcoming:
        qs = qs.filter(status_q(UPCOMING, now)).order_by("start_datetime", "pk")
    if str(params.get("past") or "").lower() in {"1", "true", "yes"}:
        qs = qs.filter(status_q(PAST, now))
    public_id_param = params.get("public_id")
    public_id_filter = (
        int(public_id_param)
        if public_id_param is not None and str(public_id_param).strip()
        else None
    )
    by_public_id = public_id_filter is not None
    if by_public_id:
        qs = qs.filter(public_id=public_id_filter).order_by()
    slug_param = str(params.get("slug") or "").strip()
    if slug_param:
        qs = qs.filter(slug=slug_param)

    id_page = qs.values("id")[: 1 if by_public_id else limit + 1]
    id_sql, id_params = id_page.query.get_compiler(using=alias).as_sql()
    conn = connections[alias]
    is_pg = conn.vendor == "postgresql"
    order_clause = (
        "e.start_datetime ASC, e.id ASC" if upcoming else "e.start_datetime DESC, e.id ASC"
    )
    # A non-null public ID is unique and the hydration joins are all to-one.
    # Cap the outer estimate too: with stale join statistics PostgreSQL can
    # otherwise cost the JSON subqueries for thousands of rows and trigger JIT.
    page_tail = "LIMIT 1" if by_public_id else f"ORDER BY {order_clause}"

    # Look up only the credited speaker's path in the same snapshot as the
    # event. The source/kind/slug index avoids a stamp read and a catalogue
    # cache lookup on an otherwise single-statement filtered request.
    person_path_expr = (
        "(SELECT pd.public_path FROM content_synceddocument pd "
        "WHERE pd.source_id = (SELECT ps.id FROM cb_content_sync_contentsource ps "
        "WHERE ps.slug = %s AND ps.is_enabled = TRUE) "
        "AND pd.content_kind = %s AND pd.slug = NULLIF(h.external_ref, '') "
        "AND pd.is_published = TRUE AND pd.public_path <> '' "
        "ORDER BY pd.stable_key DESC LIMIT 1)"
    )
    if is_pg:
        speakers_expr = (
            "COALESCE((SELECT json_agg(json_build_object("
            "'id', h.id, 'external_ref', h.external_ref, 'slug', h.slug, "
            f"'name', h.name, 'kind', h.kind, 'public_path', {person_path_expr}"
            ") ORDER BY eh.position, eh.id) "
            "FROM events_eventhost eh "
            "INNER JOIN events_host h ON h.id = eh.host_id "
            "WHERE eh.event_id = e.id AND eh.role <> 'host'), '[]'::json)"
        )
        sponsors_expr = (
            "COALESCE((SELECT json_agg(json_build_object("
            "'key', sp.key, 'name', sp.name, 'url', sp.url, "
            "'logo_asset_key', sp.logo_asset_key, 'lifecycle', sp.lifecycle, "
            "'listed', EXISTS(SELECT 1 FROM core_sponsorplacementassignment spa "
            "WHERE spa.sponsor_id = sp.id AND spa.placement_key = %s AND spa.enabled = TRUE)"
            ") ORDER BY es.position, es.id) "
            "FROM event_registrants_eventsponsor es "
            "INNER JOIN core_sponsor sp ON sp.id = es.sponsor_id "
            "WHERE es.event_id = e.id), '[]'::json)"
        )
        curated_series_expr = (
            "CASE WHEN e.event_series_id IS NULL THEN '[]'::json ELSE "
            "COALESCE((SELECT json_agg(json_build_object("
            "'public_id', he.public_id, 'slug', he.slug, 'status', he.status, "
            "'required_level', he.required_level, 'state', hs.state, 'q_total', hs.q_total"
            ") ORDER BY hec.id) "
            "FROM event_registrants_eventcohort hec "
            "INNER JOIN events_event he ON he.id = hec.event_id "
            "INNER JOIN event_qna_eventqnasession hs ON hs.event_id = he.id "
            "WHERE hec.hosts_cohort_qna = TRUE "
            "AND he.event_series_id = e.event_series_id "
            "AND hs.is_event_override = FALSE), '[]'::json) END"
        )
        curated_cohort_expr = (
            "CASE WHEN e.event_series_id IS NOT NULL OR ec.cohort_id IS NULL "
            "THEN '[]'::json ELSE "
            "COALESCE((SELECT json_agg(json_build_object("
            "'public_id', he.public_id, 'slug', he.slug, 'status', he.status, "
            "'required_level', he.required_level, 'event_series_id', he.event_series_id, "
            "'series_required_level', hes.required_level, 'state', hs.state, 'q_total', hs.q_total"
            ") ORDER BY hec.id) "
            "FROM event_registrants_eventcohort hec "
            "INNER JOIN events_event he ON he.id = hec.event_id "
            "LEFT JOIN events_eventseries hes ON hes.id = he.event_series_id "
            "INNER JOIN event_qna_eventqnasession hs ON hs.event_id = he.id "
            "WHERE hec.hosts_cohort_qna = TRUE "
            "AND hec.cohort_id = ec.cohort_id), '[]'::json) END"
        )
    else:
        speakers_expr = (
            "COALESCE((SELECT json_group_array(json_object("
            "'pos', eh.position, 'link_id', eh.id, "
            "'id', h.id, 'external_ref', h.external_ref, 'slug', h.slug, "
            f"'name', h.name, 'kind', h.kind, 'public_path', {person_path_expr})) "
            "FROM events_eventhost eh "
            "INNER JOIN events_host h ON h.id = eh.host_id "
            "WHERE eh.event_id = e.id AND eh.role <> 'host'), '[]')"
        )
        sponsors_expr = (
            "COALESCE((SELECT json_group_array(json_object("
            "'pos', es.position, 'link_id', es.id, "
            "'key', sp.key, 'name', sp.name, 'url', sp.url, "
            "'logo_asset_key', sp.logo_asset_key, 'lifecycle', sp.lifecycle, "
            "'listed', EXISTS(SELECT 1 FROM core_sponsorplacementassignment spa "
            "WHERE spa.sponsor_id = sp.id AND spa.placement_key = %s AND spa.enabled = 1))) "
            "FROM event_registrants_eventsponsor es "
            "INNER JOIN core_sponsor sp ON sp.id = es.sponsor_id "
            "WHERE es.event_id = e.id), '[]')"
        )
        curated_series_expr = (
            "CASE WHEN e.event_series_id IS NULL THEN '[]' ELSE "
            "COALESCE((SELECT json_group_array(json_object("
            "'link_id', hec.id, "
            "'public_id', he.public_id, 'slug', he.slug, 'status', he.status, "
            "'required_level', he.required_level, 'state', hs.state, 'q_total', hs.q_total)) "
            "FROM event_registrants_eventcohort hec "
            "INNER JOIN events_event he ON he.id = hec.event_id "
            "INNER JOIN event_qna_eventqnasession hs ON hs.event_id = he.id "
            "WHERE hec.hosts_cohort_qna = 1 "
            "AND he.event_series_id = e.event_series_id "
            "AND hs.is_event_override = 0), '[]') END"
        )
        curated_cohort_expr = (
            "CASE WHEN e.event_series_id IS NOT NULL OR ec.cohort_id IS NULL "
            "THEN '[]' ELSE "
            "COALESCE((SELECT json_group_array(json_object("
            "'link_id', hec.id, "
            "'public_id', he.public_id, 'slug', he.slug, 'status', he.status, "
            "'required_level', he.required_level, 'event_series_id', he.event_series_id, "
            "'series_required_level', hes.required_level, "
            "'state', hs.state, 'q_total', hs.q_total)) "
            "FROM event_registrants_eventcohort hec "
            "INNER JOIN events_event he ON he.id = hec.event_id "
            "LEFT JOIN events_eventseries hes ON hes.id = he.event_series_id "
            "INNER JOIN event_qna_eventqnasession hs ON hs.event_id = he.id "
            "WHERE hec.hosts_cohort_qna = 1 "
            "AND hec.cohort_id = ec.cohort_id), '[]') END"
        )

    sql = (
        f"WITH page AS ({id_sql}) "
        "SELECT "
        "e.id, e.content_id, e.public_id, e.slug, e.title, e.description, "
        "e.kind, e.platform, e.status, e.start_datetime, e.end_datetime, "
        "e.timezone, e.location, e.zoom_join_url, e.recording_url, "
        "e.tags, e.materials, e.published_at, e.updated_at, "
        "e.required_level, e.event_series_id, esr.required_level, "
        "oc.id, oc.banner_object_key, oc.reminders_enabled, oc.reminder_intervals, "
        "oc.sponsor_sharing_enabled, oc.collect_company, oc.sponsor_name, "
        "oc.registration_rule, oc.referral_threshold, rc.slug, rcoh.slug, "
        "ec.cohort_id, ec.hosts_cohort_qna, coh.identifier, coh.title, cf.slug, "
        "oq.id, oq.state, oq.q_total, oq.is_event_override, "
        "sq.id, sq.state, sq.q_total, "
        f"{speakers_expr}, "
        f"{sponsors_expr}, "
        f"{curated_series_expr}, "
        f"{curated_cohort_expr} "
        "FROM page "
        "INNER JOIN events_event e ON e.id = page.id "
        "LEFT JOIN events_eventseries esr ON esr.id = e.event_series_id "
        "LEFT JOIN event_registrants_eventoperatorconfig oc ON oc.event_id = e.id "
        "LEFT JOIN courses_registrationcampaign rc ON rc.id = oc.referral_campaign_id "
        "LEFT JOIN courses_course rcoh ON rcoh.id = oc.referral_cohort_id "
        "LEFT JOIN event_registrants_eventcohort ec ON ec.event_id = e.id "
        "LEFT JOIN courses_course coh ON coh.id = ec.cohort_id "
        "LEFT JOIN courses_course_family cf ON cf.id = coh.course_id "
        "LEFT JOIN event_qna_eventqnasession oq ON oq.event_id = e.id "
        "LEFT JOIN event_qna_eventqnasession sq ON sq.series_id = e.event_series_id "
        f"{page_tail}"
    )

    with conn.cursor() as cursor:
        cursor.execute(
            sql, [*id_params, PEOPLE_SOURCE_SLUG, PEOPLE_KIND, SPONSOR_PLACEMENT_PUBLIC_DIRECTORY]
        )
        rows = cursor.fetchall()

    has_more = len(rows) > limit
    rows = rows[:limit]

    origin = get_str_setting("site.origin.canonical")
    origin_base = origin.rstrip("/")
    default_reminders = list(admin_services.DEFAULT_REMINDER_INTERVALS)
    open_rule = RegistrationRule.OPEN.value
    active_lifecycle = Sponsor.Lifecycle.ACTIVE

    items: list[dict[str, Any]] = []
    for row in rows:
        (
            pk,
            content_id,
            public_id,
            slug,
            title,
            description,
            kind,
            platform,
            ev_status,
            raw_start,
            raw_end,
            ev_timezone,
            location,
            zoom_join_url,
            recording_url,
            raw_tags,
            raw_materials,
            raw_published_at,
            raw_updated_at,
            required_level,
            series_id,
            series_required_level,
            oc_id,
            banner_object_key,
            oc_reminders_enabled,
            oc_reminder_intervals,
            oc_sponsor_sharing_enabled,
            oc_collect_company,
            oc_sponsor_name,
            oc_registration_rule,
            oc_referral_threshold,
            rc_slug,
            rcoh_slug,
            ec_cohort_id,
            ec_hosts_qna,
            coh_identifier,
            coh_title,
            cf_slug,
            oq_id,
            oq_state,
            oq_q_total,
            oq_override,
            sq_id,
            sq_state,
            sq_q_total,
            raw_speakers,
            raw_sponsors,
            raw_curated_series,
            raw_curated_cohort,
        ) = row

        start_dt = _coerce_datetime(raw_start)
        end_dt = _coerce_datetime(raw_end)
        published_dt = _coerce_datetime(raw_published_at)
        updated_dt = _coerce_datetime(raw_updated_at)

        tags = _coerce_json(raw_tags, []) or []
        materials = _coerce_json(raw_materials, []) or []
        event_type, season, episode = decode_event_tags(tags)
        display_tags = [
            tag
            for tag in tags
            if isinstance(tag, str)
            and not tag.startswith(("dtc-type:", "dtc-season:", "dtc-episode:"))
        ]

        sp_list = _coerce_json(raw_speakers, [])
        if not is_pg and len(sp_list) > 1:
            sp_list.sort(key=lambda item: (item["pos"], item["link_id"]))
        speakers = [
            {
                "id": sp["id"],
                "short": sp["external_ref"] or sp["slug"],
                "name": sp["name"],
                "role": sp["kind"],
                "public_path": sp["public_path"] or "",
            }
            for sp in sp_list
        ]

        has_config = oc_id is not None
        reminders_enabled = bool(oc_reminders_enabled) if has_config else True
        parsed_intervals = _coerce_json(oc_reminder_intervals, None) if has_config else None
        reminder_intervals = (
            list(parsed_intervals)
            if parsed_intervals
            else (list(default_reminders) if reminders_enabled else [])
        )

        raw_sponsor_list = _coerce_json(raw_sponsors, [])
        if not is_pg and len(raw_sponsor_list) > 1:
            raw_sponsor_list.sort(key=lambda item: (item["pos"], item["link_id"]))
        sponsors: list[dict[str, Any]] = []
        for sp_row in raw_sponsor_list:
            listed = sp_row["lifecycle"] == active_lifecycle and bool(sp_row["listed"])
            page_url = f"/sponsors#{slugify(sp_row['name'])}" if listed else (sp_row["url"] or "")
            logo_key = sp_row.get("logo_asset_key") or ""
            logo_url = Sponsor(logo_asset_key=logo_key).logo_url if logo_key else ""
            sponsors.append(
                {
                    "key": sp_row["key"],
                    "name": sp_row["name"],
                    "logo_url": logo_url,
                    "url": page_url,
                    "external": bool(page_url) and not page_url.startswith("/"),
                }
            )

        cohort = (
            {
                "ref": f"{cf_slug}/{coh_identifier}",
                "course_slug": cf_slug,
                "identifier": coh_identifier,
                "title": coh_title,
                "path": f"/courses/{cf_slug}/{coh_identifier}",
                "hosts_qna": bool(ec_hosts_qna),
            }
            if ec_cohort_id is not None
            else None
        )

        curated_series = _coerce_json(raw_curated_series, [])
        if not is_pg and len(curated_series) > 1:
            curated_series.sort(key=lambda item: item["link_id"])
        curated_cohort = _coerce_json(raw_curated_cohort, [])
        if not is_pg and len(curated_cohort) > 1:
            curated_cohort.sort(key=lambda item: item["link_id"])

        qna_url, qna_shared = _resolve_admin_list_qna(
            public_id=public_id,
            slug=slug,
            status=ev_status,
            required_level=required_level,
            start_dt=start_dt,
            end_dt=end_dt,
            series_id=series_id,
            series_required_level=series_required_level,
            own_qna_id=oq_id,
            own_qna_state=oq_state,
            own_qna_q_total=oq_q_total,
            own_qna_override=bool(oq_override),
            series_qna_id=sq_id,
            series_qna_state=sq_state,
            series_qna_q_total=sq_q_total,
            curated_series_hosts=curated_series,
            curated_cohort_hosts=curated_cohort,
            origin_base=origin_base,
            now=now,
        )

        is_pub = ev_status in PUBLISHED_STATUSES
        derived = (
            time_status(start_dt, end_dt, now)
            if (is_pub and start_dt is not None)
            else str(ev_status)
        )
        public_path = f"/events/{public_id}/{slug}" if public_id is not None else ""
        public_url = f"{origin}{public_path}" if (public_id is not None and is_pub) else ""
        banner_url = f"/{banner_object_key.lstrip('/')}" if banner_object_key else ""

        item: dict[str, Any] = {
            "id": _coerce_uuid_str(content_id),
            "pk": pk,
            "public_id": public_id,
            "slug": slug,
            "title": title,
            "description": description,
            "type": event_type or "",
            "kind": kind,
            "platform": platform,
            "status": derived,
            "start_datetime": start_dt.isoformat() if start_dt is not None else None,
            "end_datetime": end_dt.isoformat() if end_dt is not None else None,
            "timezone": ev_timezone,
            "location": location,
            "zoom_join_url": zoom_join_url,
            "recording_url": recording_url,
            "season": season,
            "episode": episode,
            "tags": display_tags,
            "materials": list(materials),
            "speakers": speakers,
            "public_path": public_path,
            "public_url": public_url,
            "banner_url": banner_url,
            "reminders_enabled": reminders_enabled,
            "reminder_intervals": reminder_intervals,
            "sponsor_sharing_enabled": bool(oc_sponsor_sharing_enabled) if has_config else False,
            "collect_company": bool(oc_collect_company) if has_config else False,
            "sponsor_name": oc_sponsor_name if (has_config and oc_sponsor_name) else "",
        }
        if not has_config or oc_registration_rule == open_rule:
            item["registration_rule"] = open_rule
        else:
            item["registration_rule"] = oc_registration_rule
            item["referral_campaign"] = rc_slug or ""
            item["referral_cohort"] = rcoh_slug or ""
            item["referral_threshold"] = oc_referral_threshold
        item["sponsors"] = sponsors
        item["cohort"] = cohort
        item["qna_url"] = qna_url
        item["qna_shared"] = qna_shared
        item["published_at"] = published_dt.isoformat() if published_dt is not None else None
        item["updated_at"] = updated_dt.isoformat() if updated_dt is not None else None
        items.append(item)

    return {"items": items, "total_count": len(items), "limit": limit, "has_more": has_more}
