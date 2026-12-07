"""The card of each subject, and where its picture is served.

A subject is ``(kind, key)``:

* ``event`` -- a public event by its numeric id: ``/events/<id>/social``;
* ``podcast`` -- an episode by its source slug: ``/podcast/<slug>/social``;
* ``course`` -- a visible course family by slug: ``/courses/<slug>/social``;
* ``page`` -- a site page without a subject of its own (home, the events,
  courses, podcast and blog indexes): ``/social/<page>``.

``<base>`` redirects to ``<base>/<digest>.png``, the picture of what the subject
shows right now, which is the URL a page's ``og:image`` names.  Building a card
reads only records the page already reads (the event, the people catalogue,
the media records' checksums); photo bytes are fetched only to render.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Iterable
from typing import Any

from django.utils import timezone

from content.templatetags.event_art import art_headline

from .cards import CardPerson, SocialCard

KINDS = ("event", "podcast", "course", "page")

#: Site pages with no subject of their own: chip, title, subline.
PAGES: dict[str, tuple[str, str, str]] = {
    "home": (
        "Free courses",
        "Free courses for data and AI engineers",
        "Zoomcamps, events, podcast and a 100,000+ member Slack",
    ),
    "events": (
        "Events",
        "Free webinars, workshops and live podcasts on data and AI",
        "Live with practitioners · ask your questions",
    ),
    "courses": (
        "Courses",
        "Free data and AI courses with homework and real projects",
        "Zoomcamps by DataTalks.Club",
    ),
    "podcast": (
        "Podcast",
        "DataTalks.Club Podcast",
        "Conversations about data, AI and careers",
    ),
    "blog": (
        "Blog",
        "DataTalks.Club Blog",
        "Articles on data engineering, ML and AI",
    ),
}


def base_path(kind: str, key: str) -> str:
    if kind == "event":
        return f"/events/{key}/social"
    if kind == "podcast":
        return f"/podcast/{key}/social"
    if kind == "course":
        return f"/courses/{key}/social"
    return f"/social/{key}"


def image_path(kind: str, key: str, digest: str) -> str:
    return f"{base_path(kind, key)}/{digest}.png"


def _photo(image_path: str, media_available: bool) -> tuple[str, Callable[[], bytes | None] | None]:
    """The checksum of a portrait and a loader for its bytes, or nothing."""

    if not image_path or not media_available:
        return "", None
    from content import catalogue
    from content.media_store import (
        MediaStoreError,
        media_store,
        read_media_object,
        record_checksum,
    )

    record = catalogue.media_at(image_path)
    if record is None:
        return "", None
    try:
        checksum = record_checksum(record)
    except MediaStoreError:
        return "", None

    def load() -> bytes | None:
        try:
            return read_media_object(media_store(), record)
        except MediaStoreError:
            return None

    return checksum, load


def people(credits: Iterable[Any]) -> tuple[CardPerson, ...]:
    """Card faces for credits ``person_chip`` resolves (speakers, guests, instructors)."""

    from django.core.exceptions import ImproperlyConfigured

    from content.person_chip import _field, person_chip

    faces = []
    for credit in credits:
        try:
            chip = person_chip(credit)
        except ImproperlyConfigured:
            # A credit the page's chip rules reject (an off-site link, say)
            # still has a name to draw; a preview image never fails a page.
            name = _field(credit, "name", "title").strip()
            if name:
                faces.append(CardPerson(name=name))
            continue
        if not chip.name:
            continue
        ref, loader = _photo(chip.image_path, chip.media_available)
        faces.append(CardPerson(name=chip.name, photo_ref=ref, load_photo=loader))
    return tuple(faces)


def event_card_from_record(event: dict[str, Any]) -> SocialCard:
    """The card of a decorated event record (``content.event_content``)."""

    when = " · ".join(
        part for part in (event.get("display_art_date"), event.get("display_clock")) if part
    )
    return SocialCard(
        kind=str(event.get("art_kind") or "webinar"),
        chip=str(event.get("type") or "event"),
        title=art_headline(event.get("title") or ""),
        people=people(event.get("speakers") or ()),
        date_line=when,
    )


def _event_record(key: str) -> dict[str, Any] | None:
    from content.event_content import event_groups
    from events.identity import EventIdentityNotFound, resolve_public_id
    from events.queries import event_public_record

    try:
        identity = resolve_public_id(key)
    except EventIdentityNotFound:
        return None
    grouped = event_groups()
    for item in (*grouped.upcoming, *grouped.recent):
        if item.get("identity_id") == str(identity.content_id):
            return dict(item)
    try:
        return dict(event_public_record(identity))
    except EventIdentityNotFound:
        return None


def episode_card_from_record(record: dict[str, Any]) -> SocialCard:
    """The card of a published podcast episode record (``catalogue.podcast``)."""

    from content.podcast_hub import hub_episode

    item = hub_episode(dict(record))
    episode = item.episode
    return SocialCard(
        kind="podcast",
        chip="podcast",
        title=art_headline(episode.title),
        people=people(item.people),
        date_line=f"DataTalks.Club · S{episode.season} E{episode.episode}",
    )


def course_card_from_course(course: Any, *, today: dt.date | None = None) -> SocialCard:
    """The card of a course family: its title, instructors and next cohort."""

    from courses.models import Cohort

    today = today or timezone.localdate()
    instructors = [
        {
            "name": str(item.get("name", "")).strip(),
            # Only a site path is a person page; an off-site profile link is not.
            "public_path": url if (url := str(item.get("url") or "")).startswith("/") else "",
        }
        for item in (course.instructors or ())
        if isinstance(item, dict) and str(item.get("name", "")).strip()
    ]
    upcoming = (
        Cohort.objects.filter(course=course, visible=True, start_date__gte=today)
        .order_by("start_date")
        .values_list("start_date", flat=True)
        .first()
    )
    date_line = f"Next cohort starts {upcoming.day} {upcoming:%b %Y}" if upcoming else ""
    faces = people(instructors)
    return SocialCard(
        kind="course",
        chip="Free course",
        title=str(course.title),
        people=faces,
        # The event art says "N speakers" past three faces; a course has instructors.
        people_line=f"{len(faces)} instructors" if len(faces) > 3 else "",
        date_line=date_line,
    )


def page_card(key: str) -> SocialCard | None:
    if key not in PAGES:
        return None
    chip, title, line = PAGES[key]
    return SocialCard(kind="webinar", chip=chip, title=title, people_line=line)


def card_for(kind: str, key: str) -> SocialCard | None:
    """The current card of a subject, or ``None`` when there is no such subject."""

    if kind == "event":
        event = _event_record(key)
        return event_card_from_record(event) if event else None
    if kind == "podcast":
        from content import catalogue

        record = catalogue.podcast(key)
        return episode_card_from_record(dict(record)) if record else None
    if kind == "course":
        from courses.models import Course

        course = Course.objects.filter(slug=key, visible=True).first()
        return course_card_from_course(course) if course else None
    if kind == "page":
        return page_card(key)
    return None


def all_subjects() -> Iterable[tuple[str, str]]:
    """Every subject that has a card: the regenerate command's ``--all``."""

    from content import catalogue
    from content.event_content import event_groups
    from courses.models import Course

    for key in PAGES:
        yield "page", key
    grouped = event_groups()
    for item in (*grouped.upcoming, *grouped.recent):
        if item.get("public_id"):
            yield "event", str(item["public_id"])
    for record in catalogue.podcasts():
        if record.get("slug"):
            yield "podcast", str(record["slug"])
    for slug in Course.objects.filter(visible=True).values_list("slug", flat=True):
        yield "course", slug


def og_image_url(kind: str, key: str, card: SocialCard | None = None) -> str:
    """The absolute URL a page's ``og:image`` names: its card's digest URL."""

    from core.runtime_config import get_str_setting

    card = card if card is not None else card_for(kind, key)
    if card is None:
        return ""
    return f"{get_str_setting('site.origin.canonical')}{image_path(kind, key, card.digest())}"
