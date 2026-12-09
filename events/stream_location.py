"""Where a DataTalks.Club live event happens when it names no place of its own.

DataTalks.Club streams its live events on its YouTube channel, so an event
created without a location gets the site's default stream URL
(``core.operational_settings.EVENT_DEFAULT_STREAM_URL``), and the event page
shows that default while an event's own location is empty.  An explicit
location -- a venue, one video's URL, any other URL -- always wins, and an
in-person event never streams by default.
"""

from __future__ import annotations

from core.operational_settings import EVENT_DEFAULT_STREAM_URL
from core.runtime_config import get_str_setting

IN_PERSON_PLATFORM = "in_person"


def default_stream_location() -> str:
    """The configured default stream URL, or ``""`` when none is configured."""

    return get_str_setting(EVENT_DEFAULT_STREAM_URL.key).strip()


def effective_location(location: str | None, *, platform: str | None) -> str:
    """The event's own location, else the default stream URL (never for in person)."""

    own = (location or "").strip()
    if own or platform == IN_PERSON_PLATFORM:
        return own
    return default_stream_location()
