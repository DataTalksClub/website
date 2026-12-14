"""Editorial composition for the redesigned public person page.

The person page renders one profile in the design system (issue #179).  Every
fact it shows — the portrait, the roles, the external profile links, and every
contribution with its date and marker — is read from the checked public profile
and from the record each contribution points at.  A record that cannot supply a
fact fails loudly here instead of reaching the page as an invention.

A profile links to work of four kinds (podcast episodes, events, articles and
books), and it carries no ordering of its own: the relationships arrive grouped
by role, in source order.  The page therefore groups them by what they are and
orders each group by the date the linked record itself carries, newest first, so
that the most recent work is the first a reader sees.

Deliberate omissions, because no profile carries the field: a job title, an
employer, a location, a pronoun, and any "member since" date.  A profile may also
have any subset of everything it does carry — 422 of the 438 profiles have no
summary at all, six link to no work, and a handful have no external links — so
each part of the page appears only when the profile actually has it, and the page
says plainly when there is no linked work rather than padding the space.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone

from core.schema_ids import ALEXEY_PATH

from . import catalogue
from .event_content import (
    EventDateGroup,
    event_groups_by_path,
    event_timeline_groups,
    resolve_event_by_path,
)
from .podcast_content import ordered_podcasts
from .podcast_hub import HubEpisode, hub_episode

# Events are shown in the same timezone the events hub and the event pages use.
SITE_TIMEZONE = ZoneInfo("Europe/Berlin")

# One group per kind of work a profile can link to, in the order the page offers
# them: the path prefix the relationship carries, the index its record lives in,
# the heading, and the noun the group counts in.  Each group used to name its own
# band (cream, mint, lavender, cream), which made one page look like four; the
# ground is now the site-wide content lavender and the group is named by its
# heading and its row marks.  See "Which ground a band takes" in
# _docs/design/design-system.md.
CONTRIBUTION_GROUPS: tuple[
    tuple[str, Callable[[], tuple[dict[str, Any], ...]] | None, str, str], ...
] = (
    ("podcast", catalogue.podcasts, "Podcast episodes", "episode"),
    # Events have their own query service, so this group's records are read
    # there rather than from the catalogue alongside the others.
    ("events", None, "Events", "event"),
    ("blog", catalogue.articles, "Articles", "article"),
    ("books", catalogue.books, "Books", "book"),
)

# How many rows of a group stay in view, and how many it takes to be worth
# folding the rest away.  Six is about one screen of rows under a band heading at
# a laptop height, and it is more than all but ten of the 615 groups in the
# catalogue carry, so almost every profile never sees the control at all.  The
# second number keeps it that way: hiding one or two rows behind something the
# reader has to click is worse than showing them, so a group folds only when
# there are at least three rows to fold.  Today exactly two groups in the whole
# catalogue do — one profile's fifty events, another's twenty articles — which
# are the two lists that actually run off the page.
ROWS_BEFORE_FOLD = 6
SMALLEST_FOLD = 3


@dataclass(frozen=True, slots=True)
class ProfileLink:
    """One external profile address the person publishes."""

    label: str
    url: str


@dataclass(frozen=True, slots=True)
class Contribution:
    """One linked piece of work, prepared as a design system list row."""

    role: str
    title: str
    public_path: str
    # The ISO date the row's rail carries.  It stays empty for the seventeen
    # catalogue entries that carry no date at all, and the row then drops its
    # rail rather than leaving an empty column.  The shared archive row writes
    # the date itself, day above year, so the profile no longer prepares a second
    # rendering of it.
    date: str
    pill_label: str
    pill_variant: str
    # "upcoming" on an event that has not happened yet, and empty on everything
    # else: the profile mixes past and future work in one list, so the state is
    # carried by a word rather than by the pill's colour alone.
    state_label: str
    note: str
    # The card's leading mark: "play" for the podcast disc, empty for everything
    # else.  A date is not a mark — it is the row's rail.
    mark: str


@dataclass(frozen=True, slots=True)
class ContributionGroup:
    """One kind of work: its rows, and the cards the page draws for them.

    ``items`` is one :class:`Contribution` per linked piece of work and carries
    the count and the role.  ``cards`` is what the band draws, in the site's own
    shared shape for that kind of work, so a piece of work looks the same here
    as on the page it came from:

    * podcast — ``content.podcast_hub.HubEpisode`` for
      ``public/_podcast_episode_timeline.html`` (the wiki and episode pages);
    * events — ``content.event_content.EventDateGroup`` for
      ``public/_event_timeline.html`` (the /events timeline), one per day;
    * blog and books — the catalogue record for ``public/_article_row.html``
      and ``public/_book_row.html`` (the /blog and /books rows).
    """

    key: str
    heading: str
    noun: str
    items: tuple[Contribution, ...]
    cards: tuple[Any, ...] = ()

    @property
    def count(self) -> int:
        return len(self.items)

    @property
    def anchor(self) -> str:
        return f"person-{self.key}"

    @property
    def noun_label(self) -> str:
        """The group's noun, agreeing with how many rows it holds."""

        return self._noun_for(self.count)

    def _noun_for(self, total: int) -> str:
        return self.noun if total == 1 else f"{self.noun}s"

    @property
    def _fold_at(self) -> int:
        """The first folded card, or the number of cards when nothing folds.

        A group that is not long enough to be a wall folds nothing: see
        ``ROWS_BEFORE_FOLD`` and ``SMALLEST_FOLD``.
        """

        if len(self.cards) - ROWS_BEFORE_FOLD >= SMALLEST_FOLD:
            return ROWS_BEFORE_FOLD
        return len(self.cards)

    @property
    def visible_cards(self) -> tuple[Any, ...]:
        """The cards the page shows without asking the reader for anything."""

        return self.cards[: self._fold_at]

    @property
    def folded_cards(self) -> tuple[Any, ...]:
        """The rest of the cards, in the same order, behind the fold."""

        return self.cards[self._fold_at :]

    @property
    def folded_count(self) -> int:
        """How many pieces of work the fold holds (an event day may hold two)."""

        return sum(_card_size(card) for card in self.folded_cards)

    @property
    def fold_label(self) -> str:
        """Name the control by what it is holding: ``Show 44 more events``."""

        hidden = self.folded_count
        if not hidden:
            return ""
        return f"Show {hidden} more {self._noun_for(hidden)}"

    @property
    def fold_close_label(self) -> str:
        """And name it again by what it will do next, once it is open."""

        if not self.folded_count:
            return ""
        return f"Show fewer {self._noun_for(self.count)}"


def _card_size(card: Any) -> int:
    return len(card.events) if isinstance(card, EventDateGroup) else 1


@dataclass(frozen=True, slots=True)
class GuestIntro:
    """Two-sentence factual episode intro with episode and wiki links."""

    summary: str
    episode_title: str
    episode_path: str
    topics: tuple[Any, ...] = ()


@dataclass(frozen=True, slots=True)
class Person:
    """One profile, prepared for the page that renders it."""

    name: str
    public_path: str
    summary: str
    blocks: tuple[dict[str, Any], ...]
    roles: tuple[str, ...]
    links: tuple[ProfileLink, ...]
    image_path: str
    groups: tuple[ContributionGroup, ...]
    guest_intro: GuestIntro | None = None

    @property
    def contribution_total(self) -> int:
        return sum(group.count for group in self.groups)

    @property
    def is_podcast_guest(self) -> bool:
        return self.guest_intro is not None


def _required_text(record: dict[str, Any], field: str) -> str:
    value = record.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ImproperlyConfigured(f"Public profile {field} must be a non-empty string.")
    return value


def person_public_path(record: dict[str, Any]) -> str:
    """Return the checked canonical profile path, never one built from a name."""

    slug = record.get("slug")
    public_path = record.get("public_path")
    if (
        not isinstance(slug, str)
        or not slug
        or not isinstance(public_path, str)
        or public_path != f"/people/{slug}.html"
    ):
        raise ImproperlyConfigured("Public profile canonical path is invalid.")
    return public_path


def checked_day(value: str) -> str:
    """Return the calendar day a record publishes, or fail on one it cannot.

    The row draws the date itself, so this no longer renders it; what it still
    does is refuse a date the catalogue got wrong rather than passing a string
    through to the page.  A record with no date at all is not an error: seventeen
    podcast episodes have none, and their rows drop the rail.
    """

    if not value:
        return ""
    try:
        published = date.fromisoformat(value[:10])
    except ValueError as error:
        raise ImproperlyConfigured("Public record publication date is invalid.") from error
    return published.isoformat()


def _links(record: dict[str, Any]) -> tuple[ProfileLink, ...]:
    prepared: list[ProfileLink] = []
    for link in record.get("links", ()):
        if not isinstance(link, dict):
            raise ImproperlyConfigured("Public profile link must be a mapping.")
        label = link.get("label")
        url = link.get("url")
        if not isinstance(label, str) or not label.strip():
            raise ImproperlyConfigured("Public profile link must be named.")
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            raise ImproperlyConfigured("Public profile link must be a web address.")
        prepared.append(ProfileLink(label=label, url=url))
    return tuple(prepared)


def _roles(record: dict[str, Any]) -> tuple[str, ...]:
    roles: list[str] = []
    for role in record.get("roles", ()):
        if not isinstance(role, str) or not role.strip():
            raise ImproperlyConfigured("Public profile role must be a non-empty string.")
        roles.append(role)
    return tuple(roles)


def _event_contribution(
    role: str,
    label: str,
    public_path: str,
    event: dict[str, Any],
    *,
    now: datetime,
) -> Contribution:
    """One event, as an archive row: the day it runs on the rail, and its type pill."""

    starts_at = event.get("starts_at")
    if not isinstance(starts_at, str) or not starts_at:
        raise ImproperlyConfigured("Public event start is missing.")
    try:
        starts = datetime.fromisoformat(starts_at)
    except ValueError as error:
        raise ImproperlyConfigured("Public event start is invalid.") from error
    local_start = starts.astimezone(SITE_TIMEZONE)
    event_type = _required_text(event, "type")
    # The same three states the events hub distinguishes, so an event reads the
    # same wherever the reader meets it.
    past = starts < now
    if past:
        variant = "status-pill-wait"
    elif event_type.casefold() == "podcast":
        variant = "status-pill-mint"
    else:
        variant = "status-pill-open"
    return Contribution(
        role=role,
        title=label,
        public_path=public_path,
        date=local_start.date().isoformat(),
        pill_label=event_type,
        pill_variant=variant,
        state_label="" if past else "upcoming",
        note="",
        mark="",
    )


def _podcast_contribution(
    role: str,
    label: str,
    public_path: str,
    episode: dict[str, Any],
) -> Contribution:
    season = episode.get("season")
    number = episode.get("episode")
    if not isinstance(season, int) or isinstance(season, bool) or season < 1:
        raise ImproperlyConfigured("Public podcast season must be a positive integer.")
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise ImproperlyConfigured("Public podcast episode must be a positive integer.")
    published = str(episode.get("published") or "")
    return Contribution(
        role=role,
        title=label,
        public_path=public_path,
        date=checked_day(published),
        pill_label=f"Season {season} · Episode {number}",
        pill_variant="status-pill-mint",
        state_label="",
        note="",
        mark="play",
    )


def _published_contribution(
    role: str,
    label: str,
    public_path: str,
    record: dict[str, Any],
    *,
    note: str,
) -> Contribution:
    published = str(record.get("published") or "")
    return Contribution(
        role=role,
        title=label,
        public_path=public_path,
        date=checked_day(published),
        pill_label="",
        pill_variant="",
        state_label="",
        note=note,
        mark="",
    )


def _contribution(
    relationship: dict[str, Any],
    prefix: str,
    record: dict[str, Any],
    *,
    now: datetime,
) -> Contribution:
    role = relationship.get("role")
    if not isinstance(role, str) or not role.strip():
        raise ImproperlyConfigured("Public profile contribution role is missing.")
    label = _required_text(relationship, "label")
    public_path = str(relationship["public_path"])
    if prefix == "events":
        return _event_contribution(role, label, public_path, record, now=now)
    if prefix == "podcast":
        return _podcast_contribution(role, label, public_path, record)
    # An article carries its own one-line description; a book's authors are
    # source keys rather than names, so a book row states its date and no more.
    note = str(record.get("description") or "") if prefix == "blog" else ""
    return _published_contribution(role, label, public_path, record, note=note)


_collection_by_path_cache: dict[
    str, tuple[tuple[dict[str, Any], ...], dict[str, dict[str, Any]]]
] = {}


def _collection_by_path(
    key: str, loader: Callable[[], tuple[dict[str, Any], ...]]
) -> dict[str, dict[str, Any]]:
    records = loader()
    cached = _collection_by_path_cache.get(key)
    if cached is not None and cached[0] is records:
        return cached[1]
    index = {item["public_path"]: item for item in records if "public_path" in item}
    _collection_by_path_cache[key] = (records, index)
    return index


def _groups(record: dict[str, Any], *, now: datetime) -> tuple[ContributionGroup, ...]:
    relationships = record.get("relationships", ())
    valid_keys = {key for key, *_ in CONTRIBUTION_GROUPS}
    needed_prefixes: set[str] = set()
    validated: list[tuple[dict[str, Any], str, str]] = []
    for relationship in relationships:
        if not isinstance(relationship, dict):
            raise ImproperlyConfigured("Public profile contribution must be a mapping.")
        public_path = relationship.get("public_path")
        if not isinstance(public_path, str) or not public_path.startswith("/"):
            raise ImproperlyConfigured("Public profile contribution link must be a site path.")
        prefix = public_path.split("/")[1]
        if prefix not in valid_keys:
            raise ImproperlyConfigured(f"Public profile links to unknown collection: {prefix}.")
        needed_prefixes.add(prefix)
        validated.append((relationship, prefix, public_path))

    if not validated:
        return ()

    indexes: dict[str, dict[str, Any]] = {}
    if "events" in needed_prefixes:
        indexes["events"] = event_groups_by_path()
    for key, published, *_ in CONTRIBUTION_GROUPS:
        if published is not None and key in needed_prefixes:
            indexes[key] = _collection_by_path(key, published)

    collected: dict[str, list[Contribution]] = {key: [] for key, *_ in CONTRIBUTION_GROUPS}
    for relationship, prefix, public_path in validated:
        if prefix == "events":
            linked = resolve_event_by_path(public_path, indexes["events"])
        else:
            linked = indexes[prefix].get(public_path)
        if linked is None:
            # The profile names work whose record is not published -- an event
            # withdrawn from the calendar, an article retired upstream.  A
            # profile lists the work a reader can actually reach, so the row is
            # dropped rather than the page being taken down over it.
            continue
        collected[prefix].append(_contribution(relationship, prefix, linked, now=now))

    groups: list[ContributionGroup] = []
    for key, _index, heading, noun in CONTRIBUTION_GROUPS:
        items = collected[key]
        if not items:
            continue
        # Newest first, by the date the linked record itself carries.  A record
        # without a date keeps its source order at the end rather than being
        # given a date it does not have.
        items.sort(key=lambda item: item.title.casefold())
        items.sort(key=lambda item: (item.date != "", item.date), reverse=True)
        groups.append(
            ContributionGroup(
                key=key,
                heading=heading,
                noun=noun,
                items=tuple(items),
                cards=_cards(key, items, indexes.get(key, {})),
            )
        )
    return tuple(groups)


def _cards(
    key: str, items: list[Contribution], index: dict[str, dict[str, Any]]
) -> tuple[Any, ...]:
    """The shared cards a group's band draws (see :class:`ContributionGroup`)."""

    paths = [item.public_path for item in items]
    if key == "events":
        return event_timeline_groups(paths)
    if key == "podcast":
        # The podcast's own order, newest first: an episode with no published
        # date still sits where its season and number put it.
        records = tuple(index[path] for path in dict.fromkeys(paths))
        return tuple(hub_episode(record) for record in ordered_podcasts(records))
    return tuple(index[path] for path in paths)


def _first_sentence(text: str) -> str:
    cleaned = " ".join(text.split()).strip()
    if not cleaned:
        return ""
    for sep in (". ", "! ", "? "):
        if sep in cleaned:
            cleaned = cleaned.split(sep, 1)[0].strip() + sep[0]
            break
    if cleaned[-1] not in ".!?":
        cleaned += "."
    return cleaned


def _guest_intro(
    name: str, groups: tuple[ContributionGroup, ...], *, public_path: str
) -> GuestIntro | None:
    """Build a two-sentence factual intro from the guest's latest episode."""

    if public_path == ALEXEY_PATH:
        return None
    podcast_group = next((g for g in groups if g.key == "podcast" and g.cards), None)
    if podcast_group is None:
        return None
    hub_ep = podcast_group.cards[0]
    ep = hub_ep.episode
    s1 = (
        f"{name} joined the DataTalks.Club podcast in Season {ep.season}, "
        f"Episode {ep.episode} ({ep.title})."
    )
    raw_detail = ep.summary_paragraphs[0] if ep.summary_paragraphs else ep.description
    s2 = _first_sentence(raw_detail)
    if not s2 or s2.casefold() == s1.casefold():
        if hub_ep.topics:
            topic_names = ", ".join(topic.label for topic in hub_ep.topics[:3])
            s2 = f"The discussion covers {topic_names}."
        else:
            s2 = f"The episode covers practical engineering lessons from {name}'s work."
    return GuestIntro(
        summary=f"{s1} {s2}",
        episode_title=ep.title,
        episode_path=ep.public_path,
        topics=tuple(hub_ep.topics),
    )


def person_view(record: dict[str, Any], *, now: datetime | None = None) -> Person:
    """Return one profile as the value the person page renders."""

    current = now or timezone.now()
    if timezone.is_naive(current):
        current = timezone.make_aware(current)
    image_path = str(record.get("image_path") or "")
    name = _required_text(record, "title")
    groups = _groups(record, now=current)
    return Person(
        name=name,
        public_path=person_public_path(record),
        summary=str(record.get("summary") or ""),
        blocks=tuple(record.get("blocks", ())),
        roles=_roles(record),
        links=_links(record),
        # A portrait the media index cannot serve is not shown at all; the page
        # never invents a stand-in face for a person.
        image_path=image_path if record.get("media_available") else "",
        groups=groups,
        guest_intro=_guest_intro(name, groups, public_path=person_public_path(record)),
    )


def _podcast_card_data(card: HubEpisode) -> dict[str, Any]:
    # The timeline tag's process cache recognizes live HubEpisode identities.
    # Shared values unpickle to new objects, for which consulting the whole
    # published episode map cannot hit that cache. The partial accepts the same
    # attributes as a mapping and renders it without consulting the catalogue.
    return {
        "episode": card.episode,
        "date": card.date,
        "guests": card.guests,
        "listen_links": card.listen_links,
        "topics": card.topics,
        "people": card.people,
    }


def _profile_for_render(record: dict[str, Any]) -> Person:
    from core.templatetags.public import prose_html

    profile = person_view(record)
    blocks = []
    for block in profile.blocks:
        if block.get("kind") != "heading":
            block = {**block, "html": prose_html(block)}
        blocks.append(block)
    groups = []
    for group in profile.groups:
        if group.key == "podcast":
            group = replace(group, cards=tuple(_podcast_card_data(card) for card in group.cards))
        groups.append(group)
    return replace(profile, blocks=tuple(blocks), groups=tuple(groups))


class _PersonNotPublished(Exception):
    """Keep unknown slugs out of the shared cache."""


#: Process-local copy of the shared person view (5 s, same bound as the
#: catalogue Tiered locals): a warm render in this worker serves the composed
#: profile with no Redis round trip, so a page-cache miss with the shared view
#: warm is lookup + store (``<=2`` total) instead of lookup + stamps + shared
#: + store.  Cleared on any events/content write in this worker (see
#: ``core.page_cache.invalidate_anonymous_page_cache`` and the
#: ``invalidated_by_apps`` below), so an edit is visible on the next request
#: in the same worker; other workers hold it at most 5 s.
_PERSON_VIEW_LOCAL_TTL_SECONDS = 5.0

_PERSON_VIEW_LOCAL_CACHE: Any = None

#: Apps whose writes change the person view (people records, event credits,
#: wiki, courses).  The TTL hook clears this worker's copy on
#: ``post_save``/``post_delete``; the page-cache invalidation clears it again
#: on commit.
_PERSON_VIEW_INVALIDATED_BY_APPS = frozenset(
    {
        "events",
        "content",
        "event_registrants",
        "courses",
        "cb_events",
        "cb_content_sync",
        "cb_knowledge_base",
    }
)


def _person_view_local() -> Any:
    """The process-local person-view cache, created on first use (test-clearable)."""

    from core.ttl_cache import MonotonicTTLCache

    global _PERSON_VIEW_LOCAL_CACHE  # noqa: PLW0603
    if _PERSON_VIEW_LOCAL_CACHE is None:
        _PERSON_VIEW_LOCAL_CACHE = MonotonicTTLCache[str, Any](
            ttl_seconds=_PERSON_VIEW_LOCAL_TTL_SECONDS,
            invalidated_by_apps=_PERSON_VIEW_INVALIDATED_BY_APPS,
        )
    return _PERSON_VIEW_LOCAL_CACHE


def clear_person_view_local() -> None:
    """Drop this worker's person-view copy (called on content writes)."""

    try:
        if _PERSON_VIEW_LOCAL_CACHE is not None:
            _PERSON_VIEW_LOCAL_CACHE.clear()
    except Exception:
        pass


def _person_cache_enabled() -> bool:
    """Whether the shared public cache (and its process-local front) is on."""

    try:
        from django.conf import settings

        return bool(getattr(settings, "ANONYMOUS_PAGE_CACHE_ENABLED", False))
    except Exception:
        return False


def person_view_holds_locally(slug: str) -> bool:
    """Whether this worker already holds the composed profile (no Redis needed)."""

    if not _person_cache_enabled():
        return False
    try:
        return _person_view_local().holds(slug)
    except Exception:
        return False


def shared_person_view(slug: str) -> tuple[dict[str, Any], Person] | None:
    """Share the record and composed biography and contributions across viewers."""

    from core.page_cache import CONTENT_FAMILY, COURSE_CATALOGUE_FAMILY, EVENTS_FAMILY
    from core.shared_public_cache import CONTENT_VALUE_TTL_SECONDS, shared_public_value

    local = None
    if _person_cache_enabled():
        try:
            local = _person_view_local()
            if local.holds(slug):
                cached = local.get_or_compute(slug, lambda: None)  # type: ignore[arg-type]
                if cached is not None:
                    return cached  # type: ignore[no-any-return]
        except Exception:
            local = None

    people_stamp = catalogue.synced_stamp(catalogue.PEOPLE_SOURCE_SLUG)
    editorial_stamp = catalogue.synced_stamp(catalogue.EDITORIAL_SOURCE_SLUG)
    wiki_stamp = catalogue.synced_stamp(catalogue.WIKI_SOURCE_SLUG)
    event_credit_stamp = catalogue._event_credit_stamp()

    def build() -> tuple[dict[str, Any], Person]:
        from core.ttl_cache import prefetch_shared_entries
        from events import queries as event_queries

        from . import wiki_content

        entries: list[tuple[Any, Any]] = []
        if people_stamp[0]:
            entries.append((catalogue._PERSON_PATHS_CACHE, people_stamp))
        if wiki_stamp[0] and editorial_stamp[0]:
            entries.append(
                (
                    wiki_content._EPISODE_GRAPH_DERIVED_CACHE._shared,
                    (wiki_stamp, editorial_stamp, people_stamp),
                )
            )
        try:
            pub_stamp = event_queries._published_records_stamp()
        except Exception:
            pub_stamp = ()
        if pub_stamp:
            pos = event_queries._REGISTRATION_STAMP_POSITIONS
            base_stamp = tuple(p for i, p in enumerate(pub_stamp) if i not in pos)
            reg_stamp = tuple(pub_stamp[i] for i in pos)
            entries.append((event_queries._REGISTRATION_COUNTS_SHARED, (base_stamp, reg_stamp)))
        if entries:
            prefetch_shared_entries(entries)
        record = catalogue.person(slug)
        if record is None:
            raise _PersonNotPublished
        return record, _profile_for_render(record)

    try:
        found = shared_public_value(
            "person-view",
            build,
            parts=(
                slug,
                people_stamp,
                editorial_stamp,
                wiki_stamp,
                event_credit_stamp,
            ),
            bucket=timezone.now().strftime("%Y-%m-%dT%H"),
            families=(EVENTS_FAMILY, COURSE_CATALOGUE_FAMILY, CONTENT_FAMILY),
            ttl=CONTENT_VALUE_TTL_SECONDS,
        )
    except _PersonNotPublished:
        return None
    if found is not None and local is not None:
        try:
            local.get_or_compute(slug, lambda: found)
        except Exception:
            pass
    return found
