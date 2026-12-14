"""The event page's viewer-independent parts and their shared values (intake fa3ac061).

On 10 Dec 2026 a past event's page miss ran 4 statements and 33 ms of CPU:
the event's host titles (one statement), its Q&A link keyed by the minute
(two statements, rebuilt on nearly every miss) and the composed record --
speaker biographies, social card digest, JSON-LD -- built per request.

An event that is over now reads:

* its record and composed parts as one shared value (``ended_event_page``);
* the host titles of every event as one site-wide value, so a crawler
  sweeping past events after an events write pays that statement once, not
  per event;
* its Q&A link from one site-wide map of every ended event's link.

The builders live here, not in ``content.public_views``, because a shared
value is keyed by its builder's source file (``core.shared_public_cache``)
and that file changes in most releases; this one rarely does.  The values
live three days -- longer than the day a past event's page is stored -- so a
page that expires finds them still there; every events, course-catalogue or
catalogue write re-keys them at once.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from core.page_cache import (
    CONTENT_FAMILY,
    COURSE_CATALOGUE_FAMILY,
    EVENTS_FAMILY,
)
from core.shared_public_cache import CONTENT_VALUE_TTL_SECONDS, shared_public_value
from events.lifecycle import has_ended
from events.stream_location import effective_location

#: The families an event page's shared values read: the event rows (and its
#: hosts), the cohorts it may name, and the synced catalogue records it joins
#: in (speakers' people pages, podcast episodes).  They moved with the global
#: generation every key carried until a content sync orphaned every stored
#: page to refresh them; now they name the content family instead, so only
#: content, event and catalogue writes refresh them (intake 51f0348a).
EVENT_VALUE_FAMILIES = (EVENTS_FAMILY, COURSE_CATALOGUE_FAMILY, CONTENT_FAMILY)

#: Longer than a past event page's day at the origin, so the values outlive it.
PAST_EVENT_VALUE_TTL_SECONDS = 3 * 24 * 3600

_YOUTUBE_HOSTS = frozenset({"youtube.com", "youtu.be", "m.youtube.com"})

#: name -> (generation, value): site-wide reads an ended event's page builds
#: from, held per process for one events/catalogue/global generation.
_GENERATION_MEMO: dict[str, tuple[str, Any]] = {}


def _by_generation[T](name: str, read: Callable[[], T]) -> T:
    """``read()`` once per events/catalogue/global generation in this process.

    The catalogue readers behind an event page (the grouped event records, the
    people profiles, the podcast event index) re-check their database stamps
    once a minute.  A crawler sweeping past events builds each page's value
    cold, a minute or more apart, so every one of them paid those aggregates
    (production 10 Dec, after 36479e50: db_n p50 6 on past-event misses with
    the site-wide values hit).  The generation the request already read moves
    on every write those readers follow -- the same token the event's shared
    value is keyed by -- so it is as fresh as the value it builds.
    """

    from django.conf import settings

    from core.page_cache import cache_generation

    # Off (most tests), nothing moves the generation: read live.
    enabled = getattr(settings, "ANONYMOUS_PAGE_CACHE_ENABLED", False)
    generation = cache_generation(EVENT_VALUE_FAMILIES) if enabled else None
    if generation is None:
        return read()
    held = _GENERATION_MEMO.get(name)
    if held is not None and held[0] == generation:
        return held[1]
    value = read()
    _GENERATION_MEMO[name] = (generation, value)
    return value


def event_has_ended(event: dict[str, Any]) -> bool:
    """Whether the event's effective end has passed (``events.lifecycle``)."""

    start = event.get("starts_at_value")
    if not isinstance(start, datetime):
        return False
    raw_end = event.get("ends_at")
    end = datetime.fromisoformat(raw_end) if raw_end else None
    return has_ended(start, end)


def event_location(event: dict[str, Any]) -> dict[str, Any] | None:
    """Where the event page says the event happens, or ``None`` for nowhere to say.

    A URL (the default stream URL included) is a link, labelled by its host and
    path; anything else is a venue, shown as text.
    """

    place = effective_location(event.get("location"), platform=event.get("platform"))
    if not place:
        return None
    parts = urlsplit(place)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        return {"url": "", "label": place, "youtube": False}
    host = parts.netloc.casefold().removeprefix("www.")
    label = f"{host}{parts.path}".rstrip("/")
    return {"url": place, "label": label, "youtube": host in _YOUTUBE_HOSTS}


def host_titles() -> dict[int, str]:
    """Every host's title by id: one statement per events write, shared by all pages."""

    def build() -> dict[int, str]:
        from community_base.events.models import Host

        return dict(Host.objects.values_list("pk", "title"))

    return shared_public_value(
        "event-host-titles",
        build,
        families=EVENT_VALUE_FAMILIES,
        ttl=PAST_EVENT_VALUE_TTL_SECONDS,
    )


def event_page_parts(
    identity: Any,
    event: dict[str, Any],
    event_state: str,
    event_id: str,
    *,
    titles: dict[int, str] | None = None,
    held: bool = False,
) -> dict[str, Any]:
    """The event page's viewer-independent parts: the record with its speakers, and its heads.

    ``titles`` are the host titles by id; without them the event's own hosts
    are read.  ``held`` reads the site-wide catalogue collections once per
    generation (``_by_generation``) instead of re-checking their stamps.
    """

    def site_wide[T](name: str, read: Callable[[], T]) -> T:
        return _by_generation(name, read) if held else read()

    from content import catalogue
    from content.event_banners import event_banner_url
    from content.event_speakers import event_speaker_records
    from content.podcast_hub import event_episodes
    from content.public_views import _canonical, _json_ld
    from content.social_images import subjects as social_subjects
    from core.breadcrumbs import trail
    from events.queries import speaker_titles_by_id

    event = dict(event)
    # The link preview is the in-app card of the record as the catalogue holds
    # it (before the speaker biographies are joined in below), the same input
    # ``/events/<id>/social`` draws from, so the two name the same digest.
    social_card = social_subjects.event_card_from_record(event)
    canonical_path = event["public_path"]
    event["banner_url"] = event_banner_url(event)
    host_ids = [speaker["host_id"] for speaker in event["speakers"] if "host_id" in speaker]
    # The credit says who spoke; the biography belongs to that person's own
    # profile and is joined in here, so the page never carries a copy that can
    # drift from the profile it came from.
    event["speakers"] = event_speaker_records(
        event["speakers"],
        people_by_slug=site_wide("people-by-slug", catalogue.people_by_slug),
        people_by_path=site_wide("people-by-path", catalogue.people_by_path),
        speaker_titles=(
            {pk: titles[pk] for pk in host_ids if pk in titles}
            if titles is not None
            else speaker_titles_by_id(host_ids)
        ),
    )
    # A past podcast's next step is the published episode it recorded.
    episode = (
        site_wide("event-episodes", event_episodes).get(str(identity.content_id))
        if event_state == "past"
        else None
    )
    entity: dict[str, Any] = {
        "@type": "Event",
        "url": _canonical(canonical_path),
        "name": event["title"],
        "startDate": event["starts_at"],
        "eventAttendanceMode": "https://schema.org/OnlineEventAttendanceMode",
        "performer": [
            {
                "@type": "Person",
                "name": speaker["name"],
                "url": _canonical(speaker["public_path"]),
            }
            for speaker in event["speakers"]
        ],
    }
    if event["banner_url"]:
        entity["image"] = _canonical(event["banner_url"])
    if event.get("sponsors"):
        entity["sponsor"] = [
            {
                "@type": "Organization",
                "name": sponsor["name"],
                **(
                    {"url": sponsor["url"] if sponsor["external"] else _canonical(sponsor["url"])}
                    if sponsor["url"]
                    else {}
                ),
            }
            for sponsor in event["sponsors"]
        ]
    if event["ends_at"]:
        entity["endDate"] = event["ends_at"]
    place = event_location(event)
    if place is not None and place["url"]:
        from community_base.kernel.access import can_access

        if (
            can_access(None, identity)
            and (identity.event_series_id is None or can_access(None, identity.event_series))
            and not event.get("referral_rule")
        ):
            entity["location"] = {"@type": "VirtualLocation", "url": place["url"]}
    # The page names the place before and during the event. A Zoom event keeps
    # its own row (the join link stays behind a confirmed seat), and a place
    # already listed among the event's links is not repeated.
    shown_location = (
        place
        if place is not None
        and not event_has_ended(event)
        and not event.get("online_on_zoom")
        and not (place["url"] and any(link["url"] == place["url"] for link in event["links"]))
        else None
    )
    return {
        "event": event,
        "speaker_bios": any(speaker.get("bio_blocks") for speaker in event["speakers"]),
        "event_location": shown_location,
        "episode": episode,
        "og_image_url": social_subjects.og_image_url("event", event_id, social_card),
        "structured_data": _json_ld(
            entity,
            trail(("Events", "/events"), (event["title"], event["public_path"])),
        ),
    }


def ended_event_page(identity: Any, event_id: str) -> dict[str, Any] | None:
    """An event that is over: its record and page parts from the shared cache, or ``None``.

    Decided from the event row the route already read, before the catalogue:
    a hit reads nothing else, and a miss finds the record in the grouped
    events and the speakers' profiles held for the generation
    (``_by_generation``), so a sweep of past events pays no stamp aggregates.
    ``None`` -- an event still ahead or under way, or one the grouped
    catalogue does not list as started -- leaves the page to the live path.
    """

    from events.identity import canonical_detail_path
    from events.lifecycle import PUBLISHED_STATUSES

    if identity.status not in PUBLISHED_STATUSES or not has_ended(
        identity.start_datetime, identity.end_datetime
    ):
        return None

    def build() -> dict[str, Any] | None:
        from content.event_content import event_groups
        from content.public_prefetch import prefetch_public_stamps

        prefetch_public_stamps(event_detail=True)

        content_id = str(identity.content_id)
        grouped = _by_generation("event-groups", event_groups)
        item = next(
            (item for item in grouped.recent if item.get("identity_id") == content_id), None
        )
        if item is None:
            return None
        event = {**item, "public_path": canonical_detail_path(identity)}
        if not event_has_ended(event):
            return None
        # Speaker-less events (tests, quiet meetups) skip the site-wide host
        # titles read: no host_id means no title lookup.
        host_ids = [s["host_id"] for s in event.get("speakers", ()) if "host_id" in s]
        titles = host_titles() if host_ids else {}
        parts = event_page_parts(identity, event, "past", event_id, titles=titles, held=True)
        return {**parts, "event_state": "past"}

    return shared_public_value(
        "event-page-ended",
        build,
        parts=(identity.pk, event_id),
        families=EVENT_VALUE_FAMILIES,
        ttl=PAST_EVENT_VALUE_TTL_SECONDS,
    )


def live_event_page(identity: Any, event_id: str) -> dict[str, Any]:
    """Share the composed event while tracking its start and live counts.

    The value re-keys on the lifecycle state (upcoming/in_progress/past), so a
    longer TTL is safe: an event crossing its start gets a new key, and the
    registration count the bundle carries is refreshed by the page's own
    count fragment (``event_registration_count``) rather than a re-render.
    """

    from django.utils import timezone

    from content.public_prefetch import prefetch_public_stamps
    from content.public_views import _event_page_record
    from events.lifecycle import time_status

    now = timezone.now()
    state = time_status(identity.start_datetime, identity.end_datetime, now)

    def build() -> dict[str, Any]:
        prefetch_public_stamps(event_detail=True)
        event, event_state = _event_page_record(identity)
        host_ids = [s["host_id"] for s in event.get("speakers", ()) if "host_id" in s]
        titles = host_titles() if host_ids else {}
        parts = event_page_parts(identity, event, event_state, event_id, titles=titles, held=True)
        return {**parts, "event_state": event_state}

    return shared_public_value(
        "event-page-live",
        build,
        parts=(identity.pk, event_id, state),
        families=EVENT_VALUE_FAMILIES,
        ttl=3600,
    )


def _ended_qna_links() -> dict[int, Any]:
    """Every published ended event's public Q&A link (or ``None``), by event id."""

    def build() -> dict[int, Any]:
        from community_base.events.models import Event

        from events.cohorts import public_qna_links
        from events.lifecycle import PUBLISHED_STATUSES

        events = [
            event
            for event in Event.objects.filter(
                status__in=PUBLISHED_STATUSES, public_id__isnull=False
            ).select_related("cohort_link__cohort", "event_series")
            if has_ended(event.start_datetime, event.end_datetime)
        ]
        return public_qna_links(events)

    # Room reachability transitions invalidate the event family. Votes and
    # moderation that leave a link reachable do not churn this cache.
    return shared_public_value(
        "ended-event-qna-links",
        build,
        families=EVENT_VALUE_FAMILIES,
        ttl=CONTENT_VALUE_TTL_SECONDS,
    )


def ended_event_qna_link(identity: Any) -> Any:
    """The Q&A link of an event that is over: from the site-wide map, else its own value."""

    links = _ended_qna_links()
    if identity.pk in links:
        return links[identity.pk]
    # Ended after the map was built: its own day-long value.
    from events.cohorts import public_qna_link

    return shared_public_value(
        "event-qna-link-ended",
        lambda: public_qna_link(identity),
        parts=(identity.pk,),
        families=EVENT_VALUE_FAMILIES,
        ttl=CONTENT_VALUE_TTL_SECONDS,
    )


#: Seconds of building one refresher tick spends on ended events' values; the
#: rest wait for the next tick (``core.public_page_refresh`` ticks every 15 s).
PREBUILD_BUDGET_SECONDS = 20.0

#: Values built per request memo: each batch's values go out in one write.
PREBUILD_BATCH_SIZE = 25


def _prebuild_marker_key() -> str:
    from core.page_cache import _CACHE_KEY_PREFIX

    # Sorts after page keys like the other control keys (``core.page_cache``).
    return f"{_CACHE_KEY_PREFIX}:zzz-ended-event-values"


def events_upcoming_hub_data() -> dict[str, Any]:
    """Viewer-independent data for ``GET /events`` (upcoming events + sponsors).

    Reads only future rows via :func:`content.event_content.upcoming_events`
    (never grouping the 450+ past events) and caches the result under
    ``EVENT_VALUE_FAMILIES``.  If an upcoming event crosses its start time while
    cached, it is filtered out in memory and the small upcoming list is
    re-grouped in <1 ms without hitting Postgres.
    """

    from django.utils import timezone

    from content.event_content import event_date_groups, upcoming_events
    from core.sponsors import public_events_hub_sponsors

    def build() -> dict[str, Any]:
        current = timezone.now()
        if timezone.is_naive(current):
            current = timezone.make_aware(current)
        upcoming = upcoming_events(10_000, now=current)
        return {
            "upcoming": upcoming,
            "upcoming_groups": event_date_groups(list(upcoming), now=current),
            "events_hub_sponsors": public_events_hub_sponsors(),
        }

    data = shared_public_value(
        "events-upcoming-hub",
        build,
        families=EVENT_VALUE_FAMILIES,
        ttl=CONTENT_VALUE_TTL_SECONDS,
    )
    upcoming = data["upcoming"]
    if upcoming:
        now = timezone.now()
        if timezone.is_naive(now):
            now = timezone.make_aware(now)
        if upcoming[0]["starts_at_value"] <= now:
            still_upcoming = tuple(item for item in upcoming if item["starts_at_value"] > now)
            return {
                "upcoming": still_upcoming,
                "upcoming_groups": event_date_groups(list(still_upcoming), now=now),
                "events_hub_sponsors": data["events_hub_sponsors"],
            }
    return data


def event_series_page_data(slug: str) -> dict[str, Any] | None:
    """Viewer- and time-independent data for ``GET /events/series/<slug>``.

    Caches the resolved ``EventSeries``, its ordered raw event records, matching
    podcast episode links, course back-link, social card OG URL, JSON-LD, and
    schedule label under ``EVENT_VALUE_FAMILIES`` so warm requests (and
    authenticated viewers) avoid re-scanning ``published_event_records()``,
    ``event_episodes()``, and ``CohortSignupEvents``.
    """

    def build() -> dict[str, Any] | None:
        from django.utils import timezone

        from content.event_content import decorate_event_record
        from content.podcast_hub import event_episodes
        from content.public_views import (
            _canonical,
            _json_ld,
            _series_course,
            _series_seo_description,
        )
        from content.social_images import subjects as social_subjects
        from core.breadcrumbs import trail
        from events.queries import event_series_public_detail

        resolved = event_series_public_detail(slug)
        if resolved is None:
            return None
        series, raw_records = resolved
        current = timezone.now()
        if timezone.is_naive(current):
            current = timezone.make_aware(current)
        decorated = [decorate_event_record(raw, now=current) for raw in raw_records]

        canonical_path = f"/events/series/{series.slug}"
        social_card = social_subjects.series_card_from_series(series, raw_records)
        seo_description = _series_seo_description(series, len(raw_records))

        episodes_by_id: dict[str, Any] = {}
        if raw_records:
            all_episodes = event_episodes()
            for raw in raw_records:
                identity_id = str(raw.get("identity_id", ""))
                ep = all_episodes.get(identity_id)
                if ep is not None:
                    episodes_by_id[identity_id] = ep

        sub_events = []
        for item in decorated:
            sub_event: dict[str, Any] = {
                "@type": "Event",
                "name": item["title"],
                "startDate": item["starts_at"],
                "url": _canonical(item["public_path"]),
                "eventAttendanceMode": "https://schema.org/OnlineEventAttendanceMode",
            }
            if item.get("ends_at"):
                sub_event["endDate"] = item["ends_at"]
            sub_events.append(sub_event)

        structured_data = _json_ld(
            {
                "@type": "EventSeries",
                "name": series.name,
                "url": _canonical(canonical_path),
                "description": seo_description,
                "organizer": {
                    "@type": "Organization",
                    "name": "DataTalks.Club",
                    "url": _canonical("/"),
                },
                "subEvent": sub_events,
            },
            trail(("Events", "/events"), (series.name, canonical_path)),
        )

        schedule_label = ""
        if series.cadence == "weekly" and series.day_of_week is not None and series.start_time:
            schedule_label = (
                f"Weekly on {series.get_day_of_week_display()} at "
                f"{series.start_time.strftime('%H:%M')} {series.timezone}"
            )
        elif decorated:
            noun = "session" if len(decorated) == 1 else "sessions"
            first_date = decorated[0]["display_date"]
            last_date = decorated[-1]["display_date"]
            if len(decorated) == 1 or first_date == last_date:
                schedule_label = f"{len(decorated)} {noun} · {first_date}"
            else:
                schedule_label = f"{len(decorated)} {noun} · {first_date} – {last_date}"

        return {
            "series": series,
            "raw_records": raw_records,
            "episodes_by_id": episodes_by_id,
            "series_course": _series_course(series),
            "seo_description": seo_description,
            "og_image_url": social_subjects.og_image_url("series", series.slug, social_card),
            "structured_data": structured_data,
            "schedule_label": schedule_label,
        }

    return shared_public_value(
        "event-series-page",
        build,
        parts=(slug,),
        families=EVENT_VALUE_FAMILIES,
        ttl=CONTENT_VALUE_TTL_SECONDS,
    )


def prebuild_ended_event_values(*, budget_seconds: float = PREBUILD_BUDGET_SECONDS) -> int:
    """Build every ended event's page value ahead of its first visitor; the count built.

    Production, 12 Dec 2026 (10:20-14:20Z): every one of 108 ended-event page
    misses also missed ``event-page-ended`` -- crawlers visit each past event
    once in days, so the page and its value were cold together and each miss
    paid the builder (speaker records, social card digest, JSON-LD) on top of
    the render.  The background refresher (``core.public_page_refresh``) now
    builds the values of every published ended event once per events /
    course-catalogue / global generation and builder shape, newest first,
    within ``budget_seconds`` per call, remembering in the shared backend
    which it has done; an event that ends later is built on the next call.
    A visitor's miss then reads the event row and renders.
    """

    import time

    from community_base.events.models import Event

    from core.page_cache import _backend, cache_generation
    from core.request_cache import bind_request_memo, reset_request_memo
    from core.shared_public_cache import value_scope
    from events.lifecycle import PUBLISHED_STATUSES

    generation = cache_generation(EVENT_VALUE_FAMILIES)
    if generation is None:
        return 0
    scope = f"{generation}|{value_scope(ended_event_page)}"
    backend = _backend()
    marker = backend.get(_prebuild_marker_key())
    done: set[int] = (
        set(marker.get("done") or ())
        if isinstance(marker, dict) and marker.get("scope") == scope
        else set()
    )
    # Loaded as the route loads its identity (``events.identity.resolve_public_id``).
    pending = [
        event
        for event in Event.objects.filter(status__in=PUBLISHED_STATUSES, public_id__isnull=False)
        .select_related("event_series", "operator_config")
        .order_by("-start_datetime", "-pk")
        if event.pk not in done and has_ended(event.start_datetime, event.end_datetime)
    ]
    if not pending:
        return 0
    started = time.monotonic()
    built = 0
    for index in range(0, len(pending), PREBUILD_BATCH_SIZE):
        token = bind_request_memo()
        try:
            if index == 0:
                _ended_qna_links()
            for event in pending[index : index + PREBUILD_BATCH_SIZE]:
                ended_event_page(event, str(event.public_id))
                done.add(event.pk)
                built += 1
        finally:
            # Writes the batch's values in one round trip.
            reset_request_memo(token)
        backend.set(
            _prebuild_marker_key(),
            {"scope": scope, "done": sorted(done)},
            PAST_EVENT_VALUE_TTL_SECONDS,
        )
        if time.monotonic() - started >= budget_seconds:
            break
    return built
