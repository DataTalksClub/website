"""What a social card shows, and the digest that names its picture."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field

#: Bump on any change to the drawing (template, layout, fonts, palette): every
#: digest changes with it, so every page names a new URL and previews refetch.
TEMPLATE_VERSION = "4"
COURSE_TEMPLATE_VERSION = "5"
PERSON_TEMPLATE_VERSION = "person-1"

WIDTH = 1200
HEIGHT = 630

#: Card kinds and the event-art palette each one uses (light theme of
#: ``--art-<kind>-*`` in ``core/static/core/css/design-system.css``):
#: ground, blob, pill, pill text, accent.
PALETTES: dict[str, dict[str, str]] = {
    "webinar": {
        "ground": "#fdfaf3",
        "shape": "#dfe2f7",
        "pill": "#b9bff0",
        "pill_ink": "#1e2136",
        "accent": "#5a62c4",
    },
    "podcast": {
        "ground": "#fdfaf3",
        "shape": "#f3e3b5",
        "pill": "#e2c67a",
        "pill_ink": "#1e2136",
        "accent": "#8a6a1c",
    },
    "workshop": {
        "ground": "#eff5ea",
        "shape": "#dfe2f7",
        "pill": "#2b7a35",
        "pill_ink": "#ffffff",
        "accent": "#2b7a35",
    },
    "conference": {
        "ground": "#eff1fc",
        "shape": "#b9bff0",
        "pill": "#5a62c4",
        "pill_ink": "#ffffff",
        "accent": "#5a62c4",
    },
    "series": {
        "ground": "#fdfaf3",
        "shape": "#dfe2f7",
        "pill": "#5a62c4",
        "pill_ink": "#ffffff",
        "accent": "#5a62c4",
    },
    "article": {
        "ground": "#fdfaf3",
        "shape": "#dfe2f7",
        "pill": "#b9bff0",
        "pill_ink": "#1e2136",
        "accent": "#5a62c4",
    },
}
#: A course card uses the green workshop palette (the site's course colour).
PALETTES["course"] = PALETTES["workshop"]
INK = "#1e2136"


@dataclass(frozen=True, slots=True)
class CardPerson:
    """One face on the card: a name and, when the media store has one, a photo.

    ``photo_ref`` is the photo's content checksum (it goes into the digest, so a
    new portrait is a new picture); ``load_photo`` fetches the bytes and is only
    called when the PNG is actually rendered.
    """

    name: str
    photo_ref: str = ""
    load_photo: Callable[[], bytes | None] | None = field(default=None, compare=False)

    @property
    def initials(self) -> str:
        parts = [part for part in self.name.split() if part[:1].isalpha()]
        if not parts:
            return ""
        return (parts[0][0] + (parts[-1][0] if len(parts) > 1 else "")).upper()


@dataclass(frozen=True, slots=True)
class SocialCard:
    """Everything one card draws.

    ``kind`` picks the palette; ``chip`` is the pill text; ``people`` are the
    portraits; ``people_line`` overrides the names line (a page card's
    subline); ``date_line`` is the accent line under it; ``illustration``
    is a static asset path (e.g. ``core/illustrations/course-de-zoomcamp.webp``)
    drawn in the left field; ``motif`` names a vector motif (``"events"`` or
    ``"blog"``) when neither portraits nor an illustration are shown;
    ``photos_only`` draws ``people`` as nothing but their photographs.
    """

    kind: str
    chip: str
    title: str
    people: tuple[CardPerson, ...] = ()
    people_line: str = ""
    date_line: str = ""
    illustration: str = ""
    motif: str = ""
    #: The people are a bare strip of real photographs beside the illustration:
    #: no names line, no count, no initials, and nobody without a photo (a
    #: course card's instructors).
    photos_only: bool = False

    @property
    def palette(self) -> dict[str, str]:
        return PALETTES.get(self.kind, PALETTES["webinar"])

    @property
    def names_line(self) -> str:
        if self.photos_only:
            return ""
        if self.people_line:
            return self.people_line
        names = [person.name for person in self.people if person.name]
        if len(names) > 3:
            return f"{len(names)} speakers"
        if len(names) > 1:
            return ", ".join(names[:-1]) + " & " + names[-1]
        return names[0] if names else ""

    @property
    def template_version(self) -> str:
        if self.kind == "person":
            return PERSON_TEMPLATE_VERSION
        if self.photos_only:
            return COURSE_TEMPLATE_VERSION
        return TEMPLATE_VERSION

    def digest(self) -> str:
        """A stable hash of what is drawn and how; the picture's identity."""

        payload = {
            "v": self.template_version,
            "kind": self.kind,
            "chip": self.chip,
            "title": self.title,
            "people": [[person.name, person.photo_ref] for person in self.people],
            "people_line": self.people_line,
            "date_line": self.date_line,
            "illustration": self.illustration,
            "motif": self.motif,
            "photos_only": self.photos_only,
        }
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()[:20]
