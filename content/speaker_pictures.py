"""Off-site pictures of an event or a podcast episode, rendered on demand.

On the site an event or an episode is drawn in HTML (``public/_event_art.html``)
from its own record, so nothing here is needed to display it.  A PNG is needed
only where HTML cannot go: the ``og:image`` a link preview shows, and the
artwork DataOps posts to Meetup, YouTube and the podcast platforms.  This
module renders that PNG through the deployed renderer (:mod:`core.banner_generator`),
from the same decorated records the HTML tile reads, so the two cannot drift apart.

An event is dated, and banner-generator's ``dtc-event-speaker`` template draws it
(:class:`PictureSpec`, canvases ``VARIANTS``):

* ``card`` -- 1000 x 1000, the square picture (Meetup and Luma-style feeds);
* ``poster`` -- 1280 x 720, a video poster / YouTube thumbnail;
* ``social`` -- 1200 x 630, the ``og:image`` link preview.

A published episode is not a dated event: it is listened to on any day.  Its
own template, ``dtc-podcast-episode``, has no date or time slot at all, and is
laid out on a stage scaled to the canvas, so its cover is drawn at whatever
size is asked for (:class:`EpisodeSpec`, canvases ``EPISODE_VARIANTS``).  The
extra ``spotify`` canvas is the 1400 x 1400 square the podcast platforms take.

A portrait is sent inline as a ``data:`` URI read through the site's media
store, so a render never depends on the renderer reaching this site (a draft,
a local preview, a private bucket).
"""

from __future__ import annotations

import base64
import json
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, ClassVar

from core.banner_generator import render_png

from .media_store import MediaStoreError, media_store, read_media_object
from .person_chip import person_chip
from .templatetags.event_art import art_headline

EVENT_TEMPLATE = "dtc-event-speaker"
EPISODE_TEMPLATE = "dtc-podcast-episode"


@dataclass(frozen=True, slots=True)
class Canvas:
    width: int
    height: int
    size: str | None = None

    @property
    def landscape(self) -> bool:
        return self.width > self.height * 1.2


VARIANTS: dict[str, Canvas] = {
    "card": Canvas(1000, 1000, "luma"),
    "poster": Canvas(1280, 720),
    "social": Canvas(1200, 630, "og"),
}
#: An episode's canvases: the three above, and the square cover the podcast
#: platforms take.  Spotify asks for 1400 x 1400 to 3000 x 3000; 1400 keeps the
#: site's portraits (about 400 px) from being enlarged more than they need to be.
#: The episode template is drawn at the canvas's own size, never stretched from
#: the 1000 card; the event template is not laid out for it.
EPISODE_VARIANTS: dict[str, Canvas] = {**VARIANTS, "spotify": Canvas(1400, 1400)}

_PORTRAIT_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}

#: Full titles up to this length fit the 1280x720 poster at 52px+ without
#: clipping; beyond it, a colon-separated series drops its shared prefix so the
#: differentiating episode topic stays visible.
_POSTER_MAX_TITLE = 105


def poster_headline(title: object) -> str:
    """The headline for the 1280x720 YouTube poster.

    Preserves the full title whenever it fits the landscape canvas; only when a
    colon-separated title exceeds ``_POSTER_MAX_TITLE`` does it drop the
    leading series prefix so the differentiating topic remains legible.
    """

    text = str(title or "").strip()
    if len(text) <= _POSTER_MAX_TITLE or ":" not in text:
        return text
    _, tail = text.split(":", 1)
    tail = tail.strip()
    if len(tail) < 12:
        return text
    if len(tail) > _POSTER_MAX_TITLE and ":" in tail:
        topic = tail.split(":", 1)[0].strip()
        if len(topic) >= 12:
            return topic
    return tail


def _headline(title: str, canvas: Canvas) -> str:
    """The short title a canvas falls back to: the poster keeps more of a series title."""

    return poster_headline(title) if canvas == VARIANTS["poster"] else art_headline(title)


@dataclass(frozen=True, slots=True)
class PictureSpec:
    """The template fields, per canvas shape, of one dated event."""

    kind: str
    title: str
    speakers: tuple[dict[str, str], ...]
    square_date: str = ""
    square_time: str = ""
    landscape_date: str = ""
    landscape_time: str = ""
    template: ClassVar[str] = EVENT_TEMPLATE
    variants: ClassVar[dict[str, Canvas]] = VARIANTS

    def data(self, canvas: Canvas) -> dict[str, str]:
        landscape = canvas.landscape
        return {
            "kind": self.kind,
            "title": self.title,
            "headline": _headline(self.title, canvas),
            "date_label": self.landscape_date if landscape else self.square_date,
            "time_label": self.landscape_time if landscape else self.square_time,
            "speakers": json.dumps(list(self.speakers)),
        }


@dataclass(frozen=True, slots=True)
class EpisodeSpec:
    """The template fields of one published podcast episode.

    An episode is not a dated event: there is no date and no time here, and the
    episode template has no slot for either, so no finished episode picture can
    carry a recording day.  ``series`` is its season and episode line.
    """

    title: str
    speakers: tuple[dict[str, str], ...]
    series: str = ""
    template: ClassVar[str] = EPISODE_TEMPLATE
    variants: ClassVar[dict[str, Canvas]] = EPISODE_VARIANTS

    def data(self, canvas: Canvas) -> dict[str, str]:
        return {
            "title": self.title,
            "headline": _headline(self.title, canvas),
            "speakers": json.dumps(list(self.speakers)),
            "series": self.series,
        }


def _portrait(image_path: str) -> str:
    """The portrait as a ``data:`` URI, or ``""`` when the store cannot supply it."""

    from . import catalogue

    record = catalogue.media_at(image_path) if image_path else None
    if record is None:
        return ""
    content_type = _PORTRAIT_TYPES.get("." + image_path.rsplit(".", 1)[-1].casefold())
    if content_type is None:
        return ""
    try:
        payload = read_media_object(media_store(), record)
    except MediaStoreError:
        return ""
    return f"data:{content_type};base64,{base64.b64encode(payload).decode('ascii')}"


def _speakers(credits: Iterable[Any]) -> tuple[dict[str, str], ...]:
    speakers = []
    for credit in credits:
        chip = person_chip(credit)
        entry = {"name": chip.name}
        portrait = _portrait(chip.image_path) if chip.media_available else ""
        if portrait:
            entry["image_url"] = portrait
        speakers.append(entry)
    return tuple(speakers)


def event_spec(event: Mapping[str, Any]) -> PictureSpec:
    """The spec of a record from :func:`content.event_content.event_groups`."""

    return PictureSpec(
        kind=str(event.get("art_kind") or "webinar"),
        title=str(event["title"]),
        speakers=_speakers(event.get("speakers") or ()),
        square_date=str(event.get("display_art_date") or ""),
        square_time=str(event.get("display_clock") or ""),
        landscape_date=str(event.get("display_art_date") or ""),
        landscape_time=str(event.get("display_clock") or ""),
    )


def episode_spec(record: Mapping[str, Any]) -> EpisodeSpec:
    """The spec of a published podcast episode record (``catalogue.podcast``).

    Reads the episode's own facts -- its exact title, its guests and its season
    and episode -- never the dated live event that recorded it.
    """

    from .podcast_hub import hub_episode

    item = hub_episode(dict(record))
    episode = item.episode
    return EpisodeSpec(
        title=str(episode.title),
        speakers=_speakers(item.people),
        series=episode_series(episode.season, episode.episode),
    )


def episode_series(season: object, episode: object) -> str:
    """The season and episode line every episode picture carries."""

    return f"DataTalks.Club · S{season} E{episode}"


def draft_episode_spec(event: Mapping[str, Any], *, season: int, episode: int) -> EpisodeSpec:
    """The spec of a recorded episode that is not published yet.

    Before the episode's own record is published, its verified draft facts are
    those of the podcast event that recorded it (a record from
    :func:`content.event_content.event_groups`): its exact title and its guests,
    with the season and episode the episode will be published as.  The event's
    day and time are never read, so the picture is the same date-free episode
    artwork the published episode gets.
    """

    return EpisodeSpec(
        title=str(event["title"]),
        speakers=_speakers(event.get("speakers") or ()),
        series=episode_series(season, episode),
    )


def render(
    spec: PictureSpec | EpisodeSpec, variants: Iterable[str] | None = None
) -> dict[str, bytes]:
    """Render the named variants (in parallel); raises ``BannerGeneratorError``.

    The names are the spec's own canvases (all of them by default): an event has
    no ``spotify`` cover, so asking an event for one is refused.
    """

    canvases = spec.variants
    names = list(dict.fromkeys(variants if variants is not None else canvases))
    unknown = [name for name in names if name not in canvases]
    if unknown:
        raise ValueError(f"unknown picture variant: {', '.join(unknown)}")

    def one(name: str) -> bytes:
        canvas = canvases[name]
        return render_png(
            spec.template,
            spec.data(canvas),
            width=canvas.width,
            height=canvas.height,
            size=canvas.size,
        )

    with ThreadPoolExecutor(max_workers=max(len(names), 1)) as pool:
        return dict(zip(names, pool.map(one, names), strict=True))
