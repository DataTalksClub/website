"""The podcast index: one season per page, drawn as the /events timeline.

Every fact a card shows is derived here from records the database already
holds; nothing is typed in by hand:

* **date** — the episode's publication date. Omit it when the content source
  does not record one.
* **minutes** — the last timestamp of the episode's transcript, rounded.
* **guest role** — the catalogue uses the published speaker title when set,
  otherwise the opening clause of the guest's profile bio.
* **topics** — the wiki pages the knowledge graph files the episode under,
  strongest first (:func:`content.wiki_content.episode_topics`).
* **picture** — the speaker tile drawn in HTML from the episode's title and
  guests (``public/_event_art.html``), with no date: an event is dated, a
  podcast episode listened to later is not.  No stored image is read for it,
  so a renamed episode or a changed guest shows at once.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
from typing import Any

from community_base.events.models import Event, EventHost
from django.db.models import Count, Max

from core.ttl_cache import SharedTTLCache, TieredTTLCache
from events.identity import decode_event_tags
from events.lifecycle import PUBLISHED_STATUSES
from events.queries import speaker_titles_by_short

from . import catalogue, wiki_content
from .podcast_content import (
    Episode,
    Guest,
    PlatformLink,
    PodcastSeason,
    episode_view,
    ordered_podcasts,
)
from .podcast_routes import podcast_season_canonical_path
from .wiki_content import SharedConcept

#: The order the hub names listening destinations in.
HUB_LISTEN_ORDER: tuple[str, ...] = ("spotify", "apple", "youtube")
#: How many wiki topics a card names.
CARD_TOPICS = 3
#: A role longer than this is a sentence, not a role, and is left out.
ROLE_MAX_LENGTH = 60

# "<Name> is (a|an|the) <role>[, | based | who …]": the role is what follows the
# verb, up to the first clause that starts describing something else.
_ROLE = re.compile(r"\bis (?:an? |the )?(?P<role>[^;]+)")
_ROLE_END = re.compile(
    r",| based\b| who\b| whose\b| with\b| working\b| known\b| where\b| specializ"
    r"| dedicated\b| committed\b| focused\b| and has\b| and host\b| and co-?founder\b"
    r"| and author\b| and the\b| and an? \b| turned\b| from\b| currently\b| in \b| on \b"
    r"| for over\b"
)


def podcast_season_path(number: int, *, latest: int) -> str:
    """Return the public path of one season's page; the newest is the hub itself."""

    return "/podcast" if number == latest else podcast_season_canonical_path(number)


def guest_role(summary: str) -> str:
    """The short role a guest's bio opens with, or ``""`` when it has none."""

    first = summary.strip().split(". ", 1)[0]
    match = _ROLE.search(first)
    if match is None:
        return ""
    role = _ROLE_END.split(match["role"], maxsplit=1)[0].strip(" .")
    # "an experienced industry professional" describes, it does not name a role.
    if (
        not role
        or len(role) > ROLE_MAX_LENGTH
        or not role[0].isalpha()
        or role.casefold().startswith("experienced ")
    ):
        return ""
    return role[0].upper() + role[1:]


def transcript_minutes(record: dict[str, Any]) -> int | None:
    # Prefer the precomputed catalogue_metadata value when it is a valid int,
    # even when the full transcript blob is present: it is derived from the
    # same entries at sync time (``catalogue_metadata.build_catalogue_metadata``)
    # so the value matches the scan below with no O(transcript) pass.
    precomputed = record.get("transcript_minutes")
    if isinstance(precomputed, int) and not isinstance(precomputed, bool):
        return precomputed
    seconds = [
        entry["sec"]
        for entry in record.get("transcript") or ()
        if isinstance(entry, dict)
        and isinstance(entry.get("sec"), (int, float))
        and not isinstance(entry.get("sec"), bool)
    ]
    return round(max(seconds) / 60) if seconds else None


_YOUTUBE_ID = re.compile(r"(?:v=|youtu\.be/|/embed/|/live/)([A-Za-z0-9_-]{11})")
# A podcast host episode page ends in "...-e<id>" (anchor.fm, creators.spotify.com).
_HOST_EPISODE_ID = re.compile(r"-(e[0-9a-z]+)(?:[/?#]|$)")
_SPOTIFY_EPISODE_ID = re.compile(r"open\.spotify\.com/episode/([A-Za-z0-9]+)")
#: An event cannot have recorded an episode published this many days before it.
EVENT_AFTER_PUBLISH_DAYS = 3

#: How an event was tied to an episode, weakest first.
LINK_TITLE, LINK_TAG, LINK_RECORDING = 0, 1, 2


def recording_ids(urls: list[str] | tuple[str, ...]) -> frozenset[str]:
    """The recording identities named by some URLs: YouTube, host-episode and Spotify ids.

    An id is namespaced (``yt:``/``host:``/``spotify:``) so two kinds never
    collide.  Two URLs that name the same recording share an id however they
    are spelled (``watch?v=``, ``youtu.be/``, ``/live/``).
    """

    found: set[str] = set()
    for url in urls:
        if not isinstance(url, str):
            continue
        found.update(f"yt:{m}" for m in _YOUTUBE_ID.findall(url))
        if "anchor.fm" in url or "spotify.com/pod/" in url:
            found.update(f"host:{m}" for m in _HOST_EPISODE_ID.findall(url))
        found.update(f"spotify:{m}" for m in _SPOTIFY_EPISODE_ID.findall(url))
    return frozenset(found)


def episode_recording_ids(record: dict[str, Any]) -> frozenset[str]:
    """Every recording identity a catalogue episode carries."""

    urls = [str(url) for url in (record.get("links") or {}).values()]
    video = record.get("video")
    if isinstance(video, dict) and video.get("provider") == "youtube" and video.get("id"):
        urls.append(f"https://www.youtube.com/watch?v={video['id']}")
    return recording_ids(urls)


def event_recording_ids(event: dict[str, Any]) -> frozenset[str]:
    """Every recording identity an event's own links name."""

    return recording_ids([str(link.get("url", "")) for link in event.get("links") or ()])


def _kind(ident: str) -> str:
    return ident.split(":", 1)[0]


def _recordings_conflict(event_ids: frozenset[str], episode_ids: frozenset[str]) -> bool:
    """True when both sides name a recording of one kind and none is shared."""

    for kind in {_kind(i) for i in event_ids} & {_kind(i) for i in episode_ids}:
        if not {i for i in event_ids if _kind(i) == kind} & {
            i for i in episode_ids if _kind(i) == kind
        }:
            return True
    return False


def _starts_on(event: dict[str, Any]) -> date | None:
    try:
        return datetime.fromisoformat(str(event["starts_at"])).date()
    except (KeyError, ValueError):
        return None


def event_episode_conflict(event: dict[str, Any], record: dict[str, Any]) -> str | None:
    """Why an event cannot be the recording of an episode, or ``None`` when it can.

    A shared recording id is positive proof and is the only thing that ties an
    event to an episode without further evidence.  Tags and titles are hints:
    they are refused when the recording, the guest or the date disagrees.
    """

    if _recordings_conflict(event_recording_ids(event), episode_recording_ids(record)):
        return "recording"
    speakers = set(event.get("speakers") or ())
    guests = set(record.get("guests") or ())
    if speakers and guests and not speakers & guests:
        return "guest"
    starts, published = _starts_on(event), str(record.get("published") or "")[:10]
    if starts and published:
        try:
            published_on = date.fromisoformat(published)
        except ValueError:
            published_on = None
        if published_on and (starts - published_on).days > EVENT_AFTER_PUBLISH_DAYS:
            return "date"
    return None


@dataclass(frozen=True, slots=True)
class _EventIndex:
    events: tuple[dict[str, Any], ...]
    by_number: dict[tuple[int, int], dict[str, Any]]
    by_title: dict[str, dict[str, Any]]
    by_recording: dict[str, tuple[dict[str, Any], ...]]

    def match_with_link(self, record: dict[str, Any]) -> tuple[dict[str, Any], int] | None:
        """The event that recorded an episode and how it was tied to it.

        Recording identity first, then the season/episode tag, then the exact
        title; a tag or title is dropped when it conflicts with the recording,
        guest or date (:func:`event_episode_conflict`).
        """

        shared: dict[str, dict[str, Any]] = {}
        for ident in episode_recording_ids(record):
            for event in self.by_recording.get(ident, ()):
                shared[str(event["identity_id"])] = event
        if shared:
            tagged = [
                e
                for e in shared.values()
                if (e.get("season"), e.get("episode")) == (record["season"], record["episode"])
            ]
            candidates = tagged or sorted(shared.values(), key=lambda e: str(e["starts_at"]))
            return candidates[0], LINK_RECORDING
        hints: tuple[tuple[dict[str, Any] | None, int], ...] = (
            (self.by_number.get((record["season"], record["episode"])), LINK_TAG),
            (self.by_title.get(str(record.get("title", "")).strip().casefold()), LINK_TITLE),
        )
        for hinted, link in hints:
            if hinted is not None and event_episode_conflict(hinted, record) is None:
                return hinted, link
        return None

    def match(self, record: dict[str, Any]) -> dict[str, Any] | None:
        found = self.match_with_link(record)
        return found[0] if found else None


# Batch this aggregate with the other public stamps on a cold worker. Only
# Event writes invalidate it, so registrations never rebuild the episode map.
_EVENT_INDEX_STAMP_CACHE: TieredTTLCache[str, tuple[int, str]] = TieredTTLCache(
    "podcast-event-index-stamp",
    invalidated_by_labels=frozenset({Event._meta.label_lower}),
)


def _read_event_index_stamp() -> tuple[int, str]:
    agg = Event.objects.filter(status__in=PUBLISHED_STATUSES).aggregate(
        total=Count("id"), latest=Max("updated_at")
    )
    return (int(agg["total"] or 0), str(agg["latest"] or ""))


def _event_index_stamp() -> tuple[int, str]:
    from core.request_cache import memoized

    return memoized(
        "content.podcast_hub.event_index_stamp",
        lambda: _EVENT_INDEX_STAMP_CACHE.get_or_compute("published", _read_event_index_stamp),
    )


def _podcast_event_records() -> tuple[dict[str, Any], ...]:
    """Lightweight published podcast event rows for :func:`event_index`.

    Reads only the few ``Event`` columns the podcast hub and episode pages
    need, never touching ``EventOperatorConfig``, hosts, sponsors, or
    registration counts.
    """

    rows = (
        Event.objects.filter(status__in=PUBLISHED_STATUSES)
        .order_by("-start_datetime", "pk")
        .values_list(
            "content_id", "title", "tags", "start_datetime", "public_id", "slug", "materials"
        )
    )
    speakers: dict[Any, set[str]] = {}
    for content_id, key in (
        EventHost.objects.filter(event__status__in=PUBLISHED_STATUSES)
        .exclude(role="host")
        .values_list("event__content_id", "host__external_ref")
    ):
        speakers.setdefault(content_id, set()).add(str(key))
    records: list[dict[str, Any]] = []
    for content_id, title, tags, start_datetime, public_id, slug, materials in rows:
        event_type, season, episode = decode_event_tags(tags)
        if event_type != "podcast":
            continue
        records.append(
            {
                "identity_id": str(content_id),
                "public_id": public_id,
                "slug": slug,
                "title": title,
                "type": event_type,
                "season": season,
                "episode": episode,
                "starts_at": start_datetime.isoformat(),
                "links": [
                    {"label": str(m.get("label", "")), "url": str(m.get("url", ""))}
                    for m in materials or ()
                    if isinstance(m, dict)
                ],
                "speakers": sorted(speakers.get(content_id, ())),
            }
        )
    return tuple(records)


def _build_event_index(events: tuple[dict[str, Any], ...] | list[dict[str, Any]]) -> _EventIndex:
    by_number: dict[tuple[int, int], dict[str, Any]] = {}
    by_title: dict[str, dict[str, Any]] = {}
    by_recording: dict[str, list[dict[str, Any]]] = {}
    ambiguous: set[str] = set()
    podcast_events: list[dict[str, Any]] = []
    for event in events:
        if event.get("type") != "podcast":
            continue
        podcast_events.append(event)
        for ident in event_recording_ids(event):
            by_recording.setdefault(ident, []).append(event)
        if event.get("season") and event.get("episode"):
            by_number.setdefault((event["season"], event["episode"]), event)
        title = str(event.get("title", "")).strip().casefold()
        if not title:
            continue
        if title in by_title:
            ambiguous.add(title)
        by_title[title] = event
    # Two podcast events with one title cannot say which recorded the episode.
    for title in ambiguous:
        del by_title[title]
    return _EventIndex(
        events=tuple(podcast_events),
        by_number=by_number,
        by_title=by_title,
        by_recording={ident: tuple(found) for ident, found in by_recording.items()},
    )


@lru_cache(maxsize=8)
def _cached_event_index(stamp: tuple[int, str]) -> _EventIndex:
    del stamp
    return _build_event_index(_podcast_event_records())


def event_index() -> _EventIndex:
    """Index the published podcast events by season/episode and by unique title."""

    from core.request_cache import memoized

    return memoized(
        "content.podcast_hub.event_index",
        lambda: _cached_event_index(_event_index_stamp()),
    )


@dataclass(frozen=True, slots=True)
class EventEpisode:
    """The published episode a podcast event recorded, as an event page links it."""

    title: str
    public_path: str
    season: int
    episode: int


_EVENT_EPISODES_SHARED_CACHE: SharedTTLCache[
    tuple[tuple[int, str], tuple[int, str]],
    dict[str, EventEpisode],
] = SharedTTLCache(
    "podcast-event-episodes",
    ttl_seconds=3600,
)


@lru_cache(maxsize=8)
def _cached_event_episodes(
    events_stamp: tuple[int, str],
    podcast_stamp: tuple[int, str],
) -> dict[str, EventEpisode]:
    return _EVENT_EPISODES_SHARED_CACHE.get_or_compute(
        (events_stamp, podcast_stamp),
        _event_episodes,
    )


def event_episodes() -> dict[str, EventEpisode]:
    """Each published podcast event's episode, keyed by the event's ``identity_id``.

    The reverse of :meth:`_EventIndex.match`, built from it rather than beside
    it: every published episode is matched to its event once, so an events page
    resolves all of its cards from one index (the event records are the request's
    memoized read; the catalogue is the stamp-cached one).  When two episodes
    land on one event, the one whose season/episode the event is tagged with
    wins over a title match.  Cached across requests in process LRU and
    ``SharedTTLCache`` keyed on ``(events_stamp, podcast_stamp)``.
    """

    from core.request_cache import memoized

    return memoized(
        "content.podcast_hub.event_episodes",
        lambda: _cached_event_episodes(
            _event_index_stamp(),
            catalogue.synced_stamp(catalogue.EDITORIAL_SOURCE_SLUG),
        ),
    )


def _event_episodes() -> dict[str, EventEpisode]:
    index = event_index()
    found: dict[str, EventEpisode] = {}
    strength: dict[str, int] = {}
    for record in ordered_podcasts():
        matched = index.match_with_link(record)
        if matched is None or not record.get("public_path"):
            continue
        event, link = matched
        key = str(event["identity_id"])
        # A stronger tie (recording > tag > title) wins when two episodes land on one event.
        if key in found and link <= strength[key]:
            continue
        strength[key] = link
        found[key] = EventEpisode(
            title=str(record["title"]),
            public_path=str(record["public_path"]),
            season=record["season"],
            episode=record["episode"],
        )
    return found


def audit_event_episode_links(
    events: tuple[dict[str, Any], ...] | list[dict[str, Any]],
    episodes: tuple[dict[str, Any], ...] | list[dict[str, Any]],
) -> list[str]:
    """Every way a published podcast event and its episode disagree; empty when sound.

    * ``conflict`` -- an event that shares a recording with an episode, or that
      the matcher links to it, disagrees with it on recording, guest or date;
    * ``missing`` -- an event shares a recording with a published episode but
      the event page would show no episode card, or a different one.

    The matcher itself never shows a conflicting pair; this is the data check
    that says which event rows (tags, watch/listen links) need correcting.
    """

    index = _build_event_index(events)
    problems: list[str] = []
    linked: dict[str, tuple[dict[str, Any], int]] = {}
    for record in episodes:
        if not record.get("public_path"):
            continue
        label = f"S{record['season']}E{record['episode']} {record.get('slug', '')}"
        ids = episode_recording_ids(record)
        for event in index.events:
            if not ids & event_recording_ids(event):
                continue
            why = event_episode_conflict(event, record)
            if why:
                problems.append(f"conflict[{why}] event {event.get('public_id')} vs {label}")
        matched = index.match_with_link(record)
        if matched is None:
            continue
        key = str(matched[0]["identity_id"])
        if key not in linked or matched[1] > linked[key][1]:
            linked[key] = (record, matched[1])
    for record in episodes:
        if not record.get("public_path"):
            continue
        ids = episode_recording_ids(record)
        for event in index.events:
            if ids & event_recording_ids(event):
                shown = linked.get(str(event["identity_id"]))
                if shown is None or shown[0] is not record:
                    got = f"S{shown[0]['season']}E{shown[0]['episode']}" if shown else "no card"
                    problems.append(
                        f"missing event {event.get('public_id')} shares a recording with "
                        f"S{record['season']}E{record['episode']} but shows {got}"
                    )
    for event in index.events:
        shown = linked.get(str(event["identity_id"]))
        if shown is not None and (why := event_episode_conflict(event, shown[0])):
            problems.append(
                f"conflict[{why}] event {event.get('public_id')} shows "
                f"S{shown[0]['season']}E{shown[0]['episode']}"
            )
    return sorted(set(problems))


def episode_date(record: dict[str, Any]) -> date | None:
    """Return the episode's publication date when the source provides it."""

    published = str(record.get("published") or "")
    return date.fromisoformat(published[:10]) if published else None


@dataclass(frozen=True, slots=True)
class HubGuest:
    guest: Guest
    role: str


@dataclass(frozen=True, slots=True)
class HubEpisode:
    episode: Episode
    date: date | None
    minutes: int | None
    guests: tuple[HubGuest, ...]
    listen_links: tuple[PlatformLink, ...]
    topics: tuple[SharedConcept, ...]

    @property
    def people(self) -> tuple[Guest, ...]:
        """The guests the card's picture draws (``public/_event_art.html``)."""

        return tuple(item.guest for item in self.guests)

    @property
    def short_date(self) -> str:
        return f"{self.date:%b} {self.date.day}" if self.date else ""


@dataclass(frozen=True, slots=True)
class HubSeason:
    number: int
    episodes: tuple[HubEpisode, ...]

    @property
    def span(self) -> str:
        """``Aug – Oct 2026``, ``Dec 2025 – Feb 2026`` or ``Oct 2026``."""

        dates = [episode.date for episode in self.episodes if episode.date]
        if not dates:
            return ""
        first, last = min(dates), max(dates)
        if (first.year, first.month) == (last.year, last.month):
            return f"{last:%b %Y}"
        if first.year == last.year:
            return f"{first:%b} – {last:%b %Y}"
        return f"{first:%b %Y} – {last:%b %Y}"


def _hub_episode(
    record: dict[str, Any], episode: Episode, *, speaker_titles: Mapping[str, str] | None = None
) -> HubEpisode:
    by_provider = {link.provider: link for link in episode.platform_links}
    titles = speaker_titles or {}
    return HubEpisode(
        episode=episode,
        date=episode_date(record),
        minutes=transcript_minutes(record),
        guests=tuple(
            HubGuest(guest=guest, role=titles.get(guest.key) or guest_role(guest.summary))
            for guest in episode.guests
        ),
        listen_links=tuple(by_provider[key] for key in HUB_LISTEN_ORDER if key in by_provider),
        topics=wiki_content.episode_topics(record["slug"], limit=CARD_TOPICS),
    )


def hub_season(season: PodcastSeason) -> HubSeason:
    """Compose one season's timeline group from its catalogue records."""

    people = catalogue.chip_people_by_slug()
    # The hub has no show notes, so it reads no transcripts or cross-season resources.
    episodes = tuple(
        episode_view(record, people_by_slug=people, include_transcript=False)
        for record in season.episodes
    )
    speaker_titles = speaker_titles_by_short(
        guest.key for episode in episodes for guest in episode.guests
    )
    return HubSeason(
        number=season.number,
        episodes=tuple(
            _hub_episode(record, episode, speaker_titles=speaker_titles)
            for record, episode in zip(season.episodes, episodes, strict=True)
        ),
    )


def hub_episode(record: dict[str, Any]) -> HubEpisode:
    """Compose one episode's card exactly as the hub draws it (the homepage's latest)."""

    return _hub_episode(
        record,
        episode_view(
            record, people_by_slug=catalogue.chip_people_by_slug(), include_transcript=False
        ),
    )


@lru_cache(maxsize=2)
def _published_hub_episodes_map(
    editorial_stamp: tuple[int, str],
    people_stamp: tuple[int, str],
    wiki_stamp: tuple[int, str],
) -> dict[str, HubEpisode]:
    """Every published podcast episode composed as a :class:`HubEpisode`, keyed by slug.

    Bound to the podcast, people and wiki graph stamps so wiki pages and
    person profiles look up their
    episode cards in O(1) instead of rebuilding ``episode_view`` and
    ``episode_topics`` for dozens or hundreds of episodes on every request.
    """

    del editorial_stamp, people_stamp, wiki_stamp
    people = catalogue.chip_people_by_slug()
    return {
        record["slug"]: _hub_episode(
            record,
            episode_view(record, people_by_slug=people, include_transcript=False),
        )
        for record in ordered_podcasts()
        if record.get("slug")
    }


def published_hub_episodes_by_slug() -> dict[str, HubEpisode] | None:
    """Return the stamp-cached ``{slug: HubEpisode}`` map when reading live synced data."""

    editorial_stamp = catalogue.synced_stamp(catalogue.EDITORIAL_SOURCE_SLUG)
    if not editorial_stamp[0]:
        return None
    people_stamp = catalogue.synced_stamp(catalogue.PEOPLE_SOURCE_SLUG)
    wiki_stamp = catalogue.synced_stamp(catalogue.WIKI_SOURCE_SLUG)
    podcasts = catalogue.podcasts()
    if catalogue._synced_editorial("podcast", editorial_stamp, people_stamp) is not podcasts:
        return None
    return _published_hub_episodes_map(editorial_stamp, people_stamp, wiki_stamp)


def topic_episodes(wiki_path: str) -> tuple[HubEpisode, ...]:
    """Every episode about one wiki page, as hub cards, most relevant first.

    Relevance is the episode's link weight to the page in the knowledge graph
    (:func:`content.wiki_content.topic_episode_weights`); equal weights fall to
    the newer episode in the podcast's own order.
    """

    weights = wiki_content.topic_episode_weights(wiki_path)
    if not weights:
        return ()
    records = [record for record in ordered_podcasts() if record.get("slug") in weights]
    newest_first = {record["slug"]: index for index, record in enumerate(records)}
    records.sort(key=lambda record: (-weights[record["slug"]], newest_first[record["slug"]]))
    cached = published_hub_episodes_by_slug()
    if cached is not None:
        return tuple(cached[record["slug"]] for record in records if record["slug"] in cached)
    return hub_episodes(records)


def hub_episodes(
    records: tuple[dict[str, Any], ...] | list[dict[str, Any]],
) -> tuple[HubEpisode, ...]:
    """Compose several episodes as hub cards, in the order given."""

    if records:
        cached = published_hub_episodes_by_slug()
        if cached is not None and all(
            isinstance(record, dict) and record.get("slug") in cached for record in records
        ):
            return tuple(cached[record["slug"]] for record in records)
    people = catalogue.chip_people_by_slug()
    return tuple(
        _hub_episode(
            record,
            episode_view(record, people_by_slug=people, include_transcript=False),
        )
        for record in records
    )


@dataclass(frozen=True, slots=True)
class GuestProfileLink:
    """One of a guest's own profile links, with the mark the page draws for it."""

    label: str
    url: str
    icon: str


@dataclass(frozen=True, slots=True)
class GuestCard:
    """One guest as the episode page's "About the guest" card draws them."""

    guest: Guest
    role: str
    links: tuple[GuestProfileLink, ...]
    #: The guest's other episodes, newest first ("More episodes with ...").
    other_episodes: tuple[GuestEpisode, ...] = ()


@dataclass(frozen=True, slots=True)
class GuestEpisode:
    """Another episode a guest was on, as one line of links."""

    title: str
    public_path: str
    season_episode: str


@lru_cache(maxsize=2)
def _published_guest_episodes(
    editorial_stamp: tuple[int, str],
    people_stamp: tuple[int, str],
) -> dict[str, tuple[GuestEpisode, ...]]:
    """Every guest key's other episodes, newest first, keyed by catalogue stamps.

    The episode page's guest cards list each guest's other episodes; scanning
    the whole catalogue per guest per request repeats the same derivation on
    every warm hit.  The inputs move only when the episode catalogue does, so
    one stamp-keyed pass serves every card with identical bytes.
    """

    del editorial_stamp, people_stamp
    from .podcast_content import ordered_podcasts

    records = ordered_podcasts(catalogue.podcasts())
    by_guest: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        for key in record.get("guests") or ():
            by_guest.setdefault(str(key), []).append(record)
    index: dict[str, tuple[GuestEpisode, ...]] = {}
    for key, found in by_guest.items():
        found.sort(key=lambda item: (item["season"], item["episode"]), reverse=True)
        index[key] = tuple(
            GuestEpisode(
                title=item["title"],
                public_path=item["public_path"],
                season_episode=f"Season {item['season']} · Episode {item['episode']}",
            )
            for item in found
        )
    return index


def _guest_episode_index(
    records: tuple[dict[str, Any], ...] | list[dict[str, Any]],
) -> dict[str, tuple[GuestEpisode, ...]] | None:
    """Return the stamp-cached guest-episode index when ``records`` is live."""

    if not records or not isinstance(records, tuple):
        return None
    try:
        editorial_stamp = catalogue.synced_stamp(catalogue.EDITORIAL_SOURCE_SLUG)
        people_stamp = catalogue.synced_stamp(catalogue.PEOPLE_SOURCE_SLUG)
    except Exception:
        return None
    if not editorial_stamp[0]:
        return None
    from .podcast_content import ordered_podcasts

    live = catalogue.podcasts()
    if records is not live and ordered_podcasts(live) is not records:
        return None
    try:
        return _published_guest_episodes(editorial_stamp, people_stamp)
    except Exception:
        return None


#: Profile hosts the page draws a brand mark for; any other link is a website.
_LINK_ICONS: tuple[tuple[str, str], ...] = (
    ("linkedin.com", "linkedin"),
    ("x.com", "x"),
    ("twitter.com", "x"),
    ("github.com", "github"),
    ("youtube.com", "youtube"),
)


def _link_icon(url: str) -> str:
    host = re.sub(r"^https?://", "", url).split("/", 1)[0].casefold()
    for domain, icon in _LINK_ICONS:
        if host == domain or host.endswith("." + domain):
            return icon
    return "website"


def guest_cards(
    guests: tuple[Guest, ...],
    *,
    records: tuple[dict[str, Any], ...] | list[dict[str, Any]] = (),
    current_slug: str = "",
    speaker_titles: Mapping[str, str] | None = None,
) -> tuple[GuestCard, ...]:
    """Each guest with their role line, their links' marks and other episodes.

    ``records`` is the catalogue the guest's other episodes are found in; the
    episode being read (``current_slug``) is never one of them.
    """

    index = _guest_episode_index(records)
    current_public_path = ""
    if index is not None and current_slug:
        current_public_path = next(
            (
                str(item.get("public_path"))
                for item in records
                if isinstance(item, dict) and item.get("slug") == current_slug
            ),
            "",
        )

    def others(guest: Guest) -> tuple[GuestEpisode, ...]:
        if not guest.key:
            return ()
        if index is not None:
            held = index.get(guest.key, ())
            if not current_slug:
                return held
            return tuple(item for item in held if item.public_path != current_public_path)
        found = [
            record
            for record in records
            if guest.key in (record.get("guests") or ()) and record.get("slug") != current_slug
        ]
        found.sort(key=lambda record: (record["season"], record["episode"]), reverse=True)
        return tuple(
            GuestEpisode(
                title=record["title"],
                public_path=record["public_path"],
                season_episode=f"Season {record['season']} · Episode {record['episode']}",
            )
            for record in found
        )

    return tuple(
        GuestCard(
            guest=guest,
            role=(speaker_titles or {}).get(guest.key) or guest_role(guest.summary),
            links=tuple(
                GuestProfileLink(label=link.label, url=link.url, icon=_link_icon(link.url))
                for link in guest.profile_links
            ),
            other_episodes=others(guest),
        )
        for guest in guests
    )
