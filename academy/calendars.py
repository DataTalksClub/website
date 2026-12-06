"""The session calendars (``/academy/sessions/<id>.ics``), drawn from the sessions page.

Every value comes from the synced sessions page: the series name, each
session's times and title, and the calendar's own identity (its
``PRODID``, the ``UID`` domain and the stamp).  Changing the identity would make
calendar clients treat an updated file as new events, so it is content the
page carries rather than something derived here.

The text rules are RFC 5545 as the retired Astro generator applied them: a
backslash, comma and line break are escaped (a semicolon is written as is), and
lines are folded at 75 octets with CRLF and one space.  The output is byte for
byte what that generator produced for the same data, except one thing: the
files are public, so they carry no Zoom link.  A session's location and URL
are its event page on this site (where a confirmed seat sees the meeting
link), or the sessions page when the session has no event yet.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


def _escape(value: str) -> str:
    return (
        value.replace("\\", "\\\\").replace(",", "\\,").replace("\r\n", "\\n").replace("\n", "\\n")
    )


def _fold(line: str) -> str:
    parts: list[str] = []
    current = ""
    size = 0
    for character in line:
        width = len(character.encode("utf-8"))
        if size + width > (74 if parts else 75):
            parts.append(current)
            current = ""
            size = 0
        current += character
        size += width
    parts.append(current)
    return "\r\n ".join(parts)


def _stamp(instant: str) -> str:
    # 2026-11-23T16:00:00Z -> 20261123T160000Z
    return instant.replace("-", "").replace(":", "")


def _event(session: Mapping[str, Any], page: Mapping[str, Any], link: str) -> list[str]:
    calendar = page["calendar"]
    series = page["series"]["name"]
    title = f"{series} #{session['number']}: {session['title']}"
    description = f"{session['title']}\n\n{link}\n\n{calendar['note']}"
    return [
        "BEGIN:VEVENT",
        f"UID:{session['id']}@{calendar['uid_domain']}",
        f"DTSTAMP:{calendar['stamp']}",
        f"DTSTART:{_stamp(session['starts'])}",
        f"DTEND:{_stamp(session['ends'])}",
        *([f"SEQUENCE:{session['sequence']}"] if session.get("sequence") else []),
        f"SUMMARY:{_escape(title)}",
        f"DESCRIPTION:{_escape(description)}",
        f"LOCATION:{_escape(link)}",
        f"URL:{link}",
        "STATUS:CONFIRMED",
        "BEGIN:VALARM",
        "ACTION:DISPLAY",
        f"DESCRIPTION:{_escape(calendar['alarm_prefix'] + ' ' + session['title'])}",
        "TRIGGER:-PT15M",
        "END:VALARM",
        "END:VEVENT",
    ]


def calendar_for(
    page: Mapping[str, Any],
    sessions: Iterable[Mapping[str, Any]],
    *,
    fallback: str,
    links: Mapping[int, str] | None = None,
) -> str:
    """One ``text/calendar`` document holding ``sessions`` of the sessions ``page``.

    ``links`` maps a session number to its absolute event page URL; a session
    without one points to ``fallback``, the sessions page.
    """

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:{page['calendar']['prodid']}",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
    ]
    for session in sessions:
        lines.extend(_event(session, page, (links or {}).get(session["number"], fallback)))
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"
