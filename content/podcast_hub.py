"""The podcast index: one season per page, drawn as the /events timeline.

Every fact a card shows is derived here from records the database already
holds; nothing is typed in by hand:

* **date** — the episode's own ``published`` date.  The newest seasons were
  never given one in the content source, so for those the date is the start of
  the published podcast event that recorded the episode (matched by the
  event's season/episode tags, else by its exact title).
* **minutes** — the last timestamp of the episode's transcript, rounded.
* **guest role** — the opening clause of the guest's profile bio ("… is a
  Staff Data Engineer at …"); the people records carry no role field.
* **topics** — the wiki pages the knowledge graph files the episode under,
  strongest first (:func:`content.wiki_content.episode_topics`).
* **picture** — the speaker tile drawn in HTML from the episode's title and
  guests (``public/_event_art.html``), with no date: an event is dated, a
  podcast episode listened to later is not.  No stored image is read for it,
  so a renamed episode or a changed guest shows at once.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
from typing import Any

from community_base.events.models import Event
from django.db.models import Count, Max

from core.ttl_cache import MonotonicTTLCache
from events.identity import decode_event_tags
from events.lifecycle import PUBLISHED_STATUSES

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
    if "transcript_minutes" in record and "transcript" not in record:
        value = record["transcript_minutes"]
        return value if isinstance(value, int) and not isinstance(value, bool) else None
    seconds = [
        entry["sec"]
        for entry in record.get("transcript") or ()
        if isinstance(entry, dict)
        and isinstance(entry.get("sec"), (int, float))
        and not isinstance(entry.get("sec"), bool)
    ]
    return round(max(seconds) / 60) if seconds else None


@dataclass(frozen=True, slots=True)
class _EventIndex:
    by_number: dict[tuple[int, int], dict[str, Any]]
    by_title: dict[str, dict[str, Any]]

    def match(self, record: dict[str, Any]) -> dict[str, Any] | None:
        return self.by_number.get((record["season"], record["episode"])) or self.by_title.get(
            str(record.get("title", "")).strip().casefold()
        )


_EVENT_INDEX_STAMP_CACHE: MonotonicTTLCache[str, tuple[int, str]] = MonotonicTTLCache(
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
        .values_list("content_id", "title", "tags", "start_datetime", "public_id", "slug")
    )
    records: list[dict[str, Any]] = []
    for content_id, title, tags, start_datetime, public_id, slug in rows:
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
            }
        )
    return tuple(records)


def _build_event_index(events: tuple[dict[str, Any], ...] | list[dict[str, Any]]) -> _EventIndex:
    by_number: dict[tuple[int, int], dict[str, Any]] = {}
    by_title: dict[str, dict[str, Any]] = {}
    ambiguous: set[str] = set()
    for event in events:
        if event.get("type") != "podcast":
            continue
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
    return _EventIndex(by_number=by_number, by_title=by_title)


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


def event_episodes() -> dict[str, EventEpisode]:
    """Each published podcast event's episode, keyed by the event's ``identity_id``.

    The reverse of :meth:`_EventIndex.match`, built from it rather than beside
    it: every published episode is matched to its event once, so an events page
    resolves all of its cards from one index (the event records are the request's
    memoized read; the catalogue is the stamp-cached one).  When two episodes
    land on one event, the one whose season/episode the event is tagged with
    wins over a title match.  Memoized for the request.
    """

    from core.request_cache import memoized

    return memoized("content.podcast_hub.event_episodes", _event_episodes)


def _event_episodes() -> dict[str, EventEpisode]:
    index = event_index()
    found: dict[str, EventEpisode] = {}
    for record in ordered_podcasts():
        event = index.match(record)
        if event is None or not record.get("public_path"):
            continue
        key = str(event["identity_id"])
        by_number = (event.get("season"), event.get("episode")) == (
            record["season"],
            record["episode"],
        )
        if key in found and not by_number:
            continue
        found[key] = EventEpisode(
            title=str(record["title"]),
            public_path=str(record["public_path"]),
            season=record["season"],
            episode=record["episode"],
        )
    return found


def episode_date(record: dict[str, Any], events: _EventIndex) -> date | None:
    """The episode's publication date, else the day its podcast event was recorded."""

    published = str(record.get("published") or "")
    if published:
        return date.fromisoformat(published[:10])
    event = events.match(record)
    return datetime.fromisoformat(event["starts_at"]).date() if event is not None else None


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


def _hub_episode(record: dict[str, Any], episode: Episode, events: _EventIndex) -> HubEpisode:
    when = episode_date(record, events)
    by_provider = {link.provider: link for link in episode.platform_links}
    return HubEpisode(
        episode=episode,
        date=when,
        minutes=transcript_minutes(record),
        guests=tuple(
            HubGuest(guest=guest, role=guest_role(guest.summary)) for guest in episode.guests
        ),
        listen_links=tuple(by_provider[key] for key in HUB_LISTEN_ORDER if key in by_provider),
        topics=wiki_content.episode_topics(record["slug"], limit=CARD_TOPICS),
    )


def hub_season(season: PodcastSeason) -> HubSeason:
    """Compose one season's timeline group from its catalogue records."""

    events = event_index()
    people = catalogue.chip_people_by_slug()
    return HubSeason(
        number=season.number,
        episodes=tuple(
            _hub_episode(
                record,
                # The hub shows no show notes, so it reads no transcript and
                # resolves no cross-season resource (as ``season_episodes``).
                episode_view(record, people_by_slug=people, include_transcript=False),
                events,
            )
            for record in season.episodes
        ),
    )


def hub_episode(record: dict[str, Any]) -> HubEpisode:
    """Compose one episode's card exactly as the hub draws it (the homepage's latest)."""

    return _hub_episode(
        record,
        episode_view(
            record, people_by_slug=catalogue.chip_people_by_slug(), include_transcript=False
        ),
        event_index(),
    )


@lru_cache(maxsize=2)
def _published_hub_episodes_map(
    editorial_stamp: tuple[int, str],
    people_stamp: tuple[int, str],
    wiki_stamp: tuple[int, str],
    event_stamp: tuple[int, str],
) -> dict[str, HubEpisode]:
    """Every published podcast episode composed as a :class:`HubEpisode`, keyed by slug.

    Bound to the four stamps its fields depend on (podcasts, people, wiki graph
    topics, podcast event dates) so wiki pages and person profiles look up their
    episode cards in O(1) instead of rebuilding ``episode_view`` and
    ``episode_topics`` for dozens or hundreds of episodes on every request.
    """

    del editorial_stamp, people_stamp, wiki_stamp, event_stamp
    events = event_index()
    people = catalogue.chip_people_by_slug()
    return {
        record["slug"]: _hub_episode(
            record,
            episode_view(record, people_by_slug=people, include_transcript=False),
            events,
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
    event_stamp = _event_index_stamp()
    podcasts = catalogue.podcasts()
    if catalogue._synced_editorial("podcast", editorial_stamp, people_stamp) is not podcasts:
        return None
    return _published_hub_episodes_map(editorial_stamp, people_stamp, wiki_stamp, event_stamp)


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
    *,
    events: _EventIndex | None = None,
) -> tuple[HubEpisode, ...]:
    """Compose several episodes as hub cards, in the order given."""

    if events is None and records:
        cached = published_hub_episodes_by_slug()
        if cached is not None and all(
            isinstance(record, dict) and record.get("slug") in cached for record in records
        ):
            return tuple(cached[record["slug"]] for record in records)
    events = events if events is not None else event_index()
    people = catalogue.chip_people_by_slug()
    return tuple(
        _hub_episode(
            record,
            episode_view(record, people_by_slug=people, include_transcript=False),
            events,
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
) -> tuple[GuestCard, ...]:
    """Each guest with their role line, their links' marks and other episodes.

    ``records`` is the catalogue the guest's other episodes are found in; the
    episode being read (``current_slug``) is never one of them.
    """

    def others(guest: Guest) -> tuple[GuestEpisode, ...]:
        if not guest.key:
            return ()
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
            role=guest_role(guest.summary),
            links=tuple(
                GuestProfileLink(label=link.label, url=link.url, icon=_link_icon(link.url))
                for link in guest.profile_links
            ),
            other_episodes=others(guest),
        )
        for guest in guests
    )
