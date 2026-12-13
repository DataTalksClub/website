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
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from django.utils import timezone

from content.templatetags.event_art import art_headline
from core.site_stats import SITE_STATS

from .cards import CardPerson, SocialCard

KINDS = ("event", "podcast", "course", "article", "series", "person", "page")

_STATIC_DIR = Path(__file__).resolve().parent.parent.parent / "core" / "static"
_DEFAULT_COURSE_ILLUSTRATION = "core/illustrations/course-learning.webp"
#: Static cover filenames produced by legacy plain/square cover scripts; posts
#: carrying only one of these use the in-app event-style card instead.
_STATIC_COVER_FILENAMES = frozenset({"cover.png", "cover-illustration.png"})

#: Site pages with no subject of their own:
#: (kind, chip, title, people_line, date_line, illustration, motif).
PAGES: dict[str, tuple[str, str, str, str, str, str, str]] = {
    "home": (
        "webinar",
        "DataTalks.Club",
        "Free courses for data and AI engineers",
        f"Zoomcamps · Live events · Podcast · {SITE_STATS.slack_members_short} Slack",
        "datatalks.club",
        "core/illustrations/home-hero.webp",
        "",
    ),
    "events": (
        "webinar",
        "Events",
        "Free webinars, workshops and live podcasts",
        "Live with practitioners · ask your questions",
        "datatalks.club/events",
        "",
        "events",
    ),
    "courses": (
        "course",
        "Free courses",
        "Data and AI courses with real projects",
        "Homework, peer review & certificates",
        "datatalks.club/courses",
        _DEFAULT_COURSE_ILLUSTRATION,
        "",
    ),
    "podcast": (
        "podcast",
        "Podcast",
        "DataTalks.Club Podcast",
        "Conversations about data, AI and careers",
        "datatalks.club/podcast",
        "core/illustrations/podcast-hero.webp",
        "",
    ),
    "blog": (
        "article",
        "Blog",
        "DataTalks.Club Blog",
        "Practical articles on data, ML and AI",
        "datatalks.club/blog",
        "",
        "blog",
    ),
}


def base_path(kind: str, key: str) -> str:
    if kind == "event":
        return f"/events/{key}/social"
    if kind == "podcast":
        return f"/podcast/{key}/social"
    if kind == "course":
        return f"/courses/{key}/social"
    if kind == "article":
        return f"/blog/{key}/social"
    if kind == "series":
        return f"/series/{key}/social"
    if kind == "person":
        return f"/people/{key}/social.png"
    return f"/social/{key}"


def image_path(kind: str, key: str, digest: str) -> str:
    if kind == "person":
        return f"/people/{key}/social.png"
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


def people(
    credits: Iterable[Any],
    *,
    people_by_slug: dict[str, dict[str, Any]] | None = None,
    people_by_path: dict[str, dict[str, Any]] | None = None,
) -> tuple[CardPerson, ...]:
    """Card faces for credits ``person_chip`` resolves (speakers, guests, instructors)."""

    from django.core.exceptions import ImproperlyConfigured

    from content.person_chip import _field, person_chip

    faces = []
    for credit in credits:
        try:
            chip = person_chip(credit, people_by_slug=people_by_slug, people_by_path=people_by_path)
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

    from content import catalogue
    from content.podcast_content import episode_view

    by_slug, by_path, _ = catalogue.raw_people_indexes()
    episode = episode_view(dict(record), people_by_slug=by_slug, include_transcript=False)
    return SocialCard(
        kind="podcast",
        chip="podcast",
        title=art_headline(episode.title),
        people=people(episode.guests, people_by_slug=by_slug, people_by_path=by_path),
        date_line=f"DataTalks.Club · S{episode.season} E{episode.episode}",
    )


def _course_illustration(slug: str) -> str:
    candidate = f"core/illustrations/course-{slug}.webp"
    if (_STATIC_DIR / candidate).is_file():
        return candidate
    return _DEFAULT_COURSE_ILLUSTRATION


def course_card_from_course(course: Any, *, today: dt.date | None = None) -> SocialCard:
    """The card of a course family: illustration, title, instructors' photographs, next cohort."""

    from courses.models import Cohort

    today = today or timezone.localdate()
    raw_instructors = [
        item
        for item in (course.instructors or ())
        if isinstance(item, dict) and str(item.get("name", "")).strip()
    ]
    if raw_instructors:
        from content import catalogue

        by_slug, by_path, by_name = catalogue.raw_people_indexes()
    else:
        by_slug, by_path, by_name = {}, {}, {}

    instructors = []
    for item in raw_instructors:
        name = str(item.get("name", "")).strip()
        url = str(item.get("url") or "")
        matched = by_name.get(name.lower()) if not url.startswith("/") else None
        instructors.append(
            {
                "name": name,
                "key": str(matched.get("slug") or "") if matched else "",
                # Only a site path is a person page; an off-site profile link is not.
                "public_path": (
                    url
                    if url.startswith("/")
                    else (str(matched.get("public_path") or "") if matched else "")
                ),
            }
        )
    prefetched = getattr(course, "_prefetched_objects_cache", None) or {}
    if "cohorts" in prefetched:
        upcoming_dates = [
            cohort.start_date
            for cohort in prefetched["cohorts"]
            if cohort.visible and cohort.start_date is not None and cohort.start_date >= today
        ]
        upcoming = min(upcoming_dates) if upcoming_dates else None
    else:
        upcoming = (
            Cohort.objects.filter(course=course, visible=True, start_date__gte=today)
            .order_by("start_date")
            .values_list("start_date", flat=True)
            .first()
        )
    date_line = f"Next cohort starts {upcoming.day} {upcoming:%b %Y}" if upcoming else ""
    faces = people(instructors, people_by_slug=by_slug, people_by_path=by_path)
    return SocialCard(
        kind="course",
        chip="Free course",
        title=str(course.title),
        # The instructors are their photographs and nothing else: no count,
        # names, initials or stand-ins (owner, 2026-12-11).
        people=faces,
        photos_only=True,
        date_line=date_line,
        illustration=_course_illustration(str(course.slug)),
    )


def article_uses_in_app_social_card(article: Mapping[str, Any]) -> bool:
    """Whether ``article`` should render an in-app event-style social card.

    An article uses the in-app card unless it carries a real designed
    landscape illustration of its own:

    * no ``social_image_path``;
    * ``preview_og_path`` is set (legacy Lambda-generated ``dtc-article`` card);
    * ``card_path`` is square (``card_width == card_height``, e.g. 1000x1000);
    * ``social_image_path`` is a legacy static cover filename (``cover.png`` or
      ``cover-illustration.png``).
    """

    if article.get("preview_og_path"):
        return True
    path = str(article.get("social_image_path") or "").strip()
    if not path:
        return True
    if PurePosixPath(path).name in _STATIC_COVER_FILENAMES:
        return True
    width = article.get("card_width")
    height = article.get("card_height")
    if width and height and width == height:
        return True
    return False


def _format_published_date(raw: object) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        parsed = dt.date.fromisoformat(text[:10])
    except ValueError:
        return text
    return f"{parsed.day} {parsed:%b %Y}"


def article_card_from_record(article: Mapping[str, Any]) -> SocialCard:
    """The card of a blog article: chip, title, author portrait(s) and date."""

    authors = article.get("author_profiles") or ()
    date_line = _format_published_date(article.get("published")) or "datatalks.club/blog"
    return SocialCard(
        kind="article",
        chip="Blog",
        title=art_headline(str(article.get("title") or "")),
        people=people(authors),
        date_line=date_line,
    )


def series_card(
    *,
    title: str,
    subtitle: str = "",
    session_summary: str = "",
    host: CardPerson | None = None,
    people_list: tuple[CardPerson, ...] = (),
    chip: str = "Free live series",
) -> SocialCard:
    """Build an event-series card from plain inputs (no model coupling)."""

    faces = people_list or ((host,) if host is not None else ())
    return SocialCard(
        kind="series",
        chip=chip,
        title=art_headline(title),
        people=faces,
        people_line=subtitle,
        date_line=session_summary,
    )


def series_card_from_series(series: Any, events: Iterable[Mapping[str, Any]]) -> SocialCard:
    """Build the social card of a database-backed ``EventSeries`` and its events."""

    from content.event_content import SITE_TIMEZONE

    event_list = list(events)
    seen_speakers: set[str] = set()
    unique_speakers: list[Mapping[str, Any]] = []
    for event in event_list:
        for speaker in event.get("speakers") or ():
            if not isinstance(speaker, Mapping):
                continue
            identity = str(
                speaker.get("key") or speaker.get("public_path") or speaker.get("name") or ""
            ).strip()
            if not identity or identity in seen_speakers:
                continue
            seen_speakers.add(identity)
            unique_speakers.append(speaker)

    if unique_speakers:
        from content import catalogue

        by_slug, by_path, _ = catalogue.raw_people_indexes()
        faces = people(unique_speakers, people_by_slug=by_slug, people_by_path=by_path)
    else:
        faces = ()
    if len(faces) == 1:
        subtitle = f"with {faces[0].name}"
    elif len(faces) > 3:
        subtitle = f"{len(faces)} speakers"
    else:
        subtitle = ""

    count = len(event_list)
    noun = "session" if count == 1 else "sessions"
    first_date = ""
    if event_list:
        raw_start = str(event_list[0].get("starts_at") or "").strip()
        if raw_start:
            try:
                local_start = dt.datetime.fromisoformat(raw_start).astimezone(SITE_TIMEZONE)
                first_date = f"{local_start.day} {local_start:%b %Y}"
            except ValueError:
                first_date = ""
    session_summary = f"{count} {noun} · from {first_date}" if first_date else f"{count} {noun}"
    return series_card(
        title=str(series.name),
        subtitle=subtitle,
        session_summary=session_summary,
        people_list=faces,
    )


def person_card_from_record(
    record: Mapping[str, Any],
    *,
    portrait_loader: Callable[[dict[str, Any]], bytes | None] | None = None,
) -> SocialCard:
    """The card of a published person profile (``catalogue.people``)."""

    from content.person_social import person_card_role, person_roles

    data = dict(record)
    slug = str(data.get("slug") or "").strip()
    name = str(data.get("title") or "")
    role = person_card_role(data, person_roles(data))
    image_path_value = str(data.get("image_path") or "")
    media_available = bool(data.get("media_available", bool(image_path_value)))
    photo_ref, default_loader = _photo(image_path_value, media_available)
    loader = (lambda: portrait_loader(data)) if portrait_loader is not None else default_loader
    return SocialCard(
        kind="person",
        chip="Speaker",
        title=name,
        people=(CardPerson(name=name, photo_ref=photo_ref, load_photo=loader),),
        people_line=role,
        date_line=slug,
    )


def page_card(key: str) -> SocialCard | None:
    if key not in PAGES:
        return None
    kind, chip, title, line, date_line, illustration, motif = PAGES[key]
    return SocialCard(
        kind=kind,
        chip=chip,
        title=title,
        people_line=line,
        date_line=date_line,
        illustration=illustration,
        motif=motif,
    )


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
    if kind == "article":
        from content import catalogue

        record = catalogue.article(key)
        return article_card_from_record(record) if record else None
    if kind == "series":
        from events.queries import event_series_public_detail

        resolved = event_series_public_detail(key)
        if resolved is None:
            return None
        series, series_events = resolved
        return series_card_from_series(series, series_events)
    if kind == "person":
        from content import catalogue

        record = catalogue.person(key)
        return person_card_from_record(record) if record else None
    if kind == "page":
        return page_card(key)
    return None


def all_subjects() -> Iterable[tuple[str, str]]:
    """Every subject that has a card: the regenerate command's ``--all``."""

    from content import catalogue
    from content.event_content import event_groups
    from courses.models import Course
    from events.queries import public_event_series_for_sitemap, published_event_records

    for key in PAGES:
        yield "page", key
    for path, _ in public_event_series_for_sitemap():
        slug = path.rsplit("/", 1)[-1]
        if slug:
            yield "series", slug
    seen_events: set[str] = set()
    grouped = event_groups()
    for item in (*grouped.upcoming, *grouped.recent):
        public_id = item.get("public_id")
        if public_id:
            key = str(public_id)
            seen_events.add(key)
            yield "event", key
    for item in published_event_records():
        public_id = item.get("public_id")
        if public_id:
            key = str(public_id)
            if key not in seen_events:
                seen_events.add(key)
                yield "event", key
    for record in catalogue.podcasts():
        if record.get("slug"):
            yield "podcast", str(record["slug"])
    for slug in Course.objects.filter(visible=True).values_list("slug", flat=True):
        yield "course", slug
    for record in catalogue.articles():
        if record.get("slug") and article_uses_in_app_social_card(record):
            yield "article", str(record["slug"])
    for record in catalogue.people():
        if record.get("slug"):
            yield "person", str(record["slug"])


def shared_card_digest(kind: str, key: str) -> str | None:
    """The current card digest of ``(kind, key)`` from the shared cache, or ``None``.

    Caches the digest under the subject's invalidation families so repeat image
    requests and redirects do not re-load the full catalogue or event index just
    to verify whether a digest URL is still current.
    """

    if kind not in KINDS:
        return None
    if kind == "page":
        card = page_card(key)
        return card.digest() if card is not None else None

    from core.page_cache import CONTENT_FAMILY, COURSE_CATALOGUE_FAMILY, EVENTS_FAMILY
    from core.shared_public_cache import CONTENT_VALUE_TTL_SECONDS, shared_public_value

    if kind in {"event", "series"}:
        families: tuple[str, ...] = (EVENTS_FAMILY, CONTENT_FAMILY)
    elif kind == "course":
        families = (COURSE_CATALOGUE_FAMILY, CONTENT_FAMILY)
    else:
        families = (CONTENT_FAMILY,)

    bucket = timezone.localdate().isoformat() if kind == "course" else ""

    def build() -> str:
        from content.public_prefetch import prefetch_public_stamps

        prefetch_public_stamps()
        card = card_for(kind, key)
        return card.digest() if card is not None else ""

    digest = shared_public_value(
        "social-card-digest",
        build,
        parts=(kind, key),
        bucket=bucket,
        families=families,
        ttl=CONTENT_VALUE_TTL_SECONDS,
    )
    return digest or None


def og_image_url(kind: str, key: str, card: SocialCard | None = None) -> str:
    """The absolute URL a page's ``og:image`` names: its card's digest URL."""

    from core.runtime_config import get_str_setting

    card = card if card is not None else card_for(kind, key)
    if card is None:
        return ""
    return f"{get_str_setting('site.origin.canonical')}{image_path(kind, key, card.digest())}"
