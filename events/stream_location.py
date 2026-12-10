"""Where a DataTalks.Club live event happens when it names no place of its own.

DataTalks.Club streams its live events on its YouTube channel, so an event
created without a location gets the site's default stream URL
(``core.operational_settings.EVENT_DEFAULT_STREAM_URL``), and the event page
shows that default while an event's own location is empty.  An explicit
location -- a venue, one video's URL, any other URL -- always wins, and an
in-person event never streams by default.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

from core.operational_settings import EVENT_DEFAULT_STREAM_URL
from core.runtime_config import get_str_setting

IN_PERSON_PLATFORM = "in_person"
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com"})


def youtube_stream_url(raw: str) -> str:
    """Canonical HTTPS watch URL for an exact YouTube video, or an empty string."""
    url = raw.strip()
    if not url or len(url) > 2048 or any(char.isspace() or ord(char) < 32 for char in url):
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme != "https":
        return ""
    segments = parts.path.strip("/").split("/")
    if parts.netloc.lower() == "youtu.be" and len(segments) == 1:
        video = segments[0]
    elif parts.netloc.lower() in _YOUTUBE_HOSTS and parts.path == "/watch":
        videos = parse_qs(parts.query, keep_blank_values=True).get("v", [])
        video = videos[0] if len(videos) == 1 else ""
    elif parts.netloc.lower() in _YOUTUBE_HOSTS and len(segments) == 2 and segments[0] == "live":
        video = segments[1]
    else:
        return ""
    return f"https://www.youtube.com/watch?v={video}" if _VIDEO_ID.fullmatch(video) else ""


def default_stream_location() -> str:
    """The configured default stream URL, or ``""`` when none is configured."""

    return get_str_setting(EVENT_DEFAULT_STREAM_URL.key).strip()


def effective_location(location: str | None, *, platform: str | None) -> str:
    """The event's own location, else the default stream URL (never for in person)."""

    own = (location or "").strip()
    if own or platform == IN_PERSON_PLATFORM:
        return own
    return default_stream_location()
