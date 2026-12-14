"""The ICS calendar invite a confirmed event seat carries (AISL parity).

A signed-in visitor's one click (``content.public_views.event_register``) and
the emailed confirmation link seat them through the one seat service
(``events.registration.register_seat``); the seat's own "you're registered"
email (``event_registrants.registrant_mail``) carries this invite as the
``calendar_alternative`` iTIP part, so the inbox shows a real calendar
invitation beside the Google Calendar link: ``METHOD:REQUEST`` for a new or
updated seat, a stable UID per event (``event-<public_id>@datatalks.club``)
so a resend updates the entry instead of duplicating it, and ``SEQUENCE``
from ``Event.ics_sequence`` (bumped on every reschedule or cancellation).

The join destination mirrors the mail: a Zoom event points at the gated
``public-event-join`` redirect (the raw Zoom link never leaves the server),
a prepared YouTube broadcast at its video, and other events at their public page.
"""

from __future__ import annotations

from datetime import timedelta
from email.utils import parseaddr
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils import timezone
from icalendar import Calendar, vCalAddress, vText
from icalendar import Event as ICalEvent

#: Cap the description pasted into DESCRIPTION so a giant event body cannot
#: bloat the invite beyond mail-client size limits (mirrors AISL).
MAX_DESCRIPTION_CHARS = 2000


class InvalidCalendarOrganizerError(ValueError):
    """The transactional sender cannot form a safe ORGANIZER."""


def normalize_calendar_organizer_email(sender: Any) -> str:
    """Return the one valid bare mailbox encoded by ``sender``.

    A transactional ``From`` may carry a display name (``Name
    <box@example.com>``), but an iCalendar ORGANIZER URI is ``mailto:`` plus
    the mailbox only. Control characters, multi-address and header-injection
    values fail closed.
    """

    raw_value = str(sender or "")
    if any(ord(char) < 32 or ord(char) == 127 for char in raw_value):
        raise InvalidCalendarOrganizerError(
            "Transactional sender must contain exactly one valid mailbox for calendar ORGANIZER."
        )
    value = raw_value.strip()
    if not value:
        raise InvalidCalendarOrganizerError(
            "Transactional sender must contain exactly one valid mailbox for calendar ORGANIZER."
        )
    from email.utils import getaddresses

    parsed = getaddresses([value], strict=True)
    if len(parsed) != 1:
        raise InvalidCalendarOrganizerError(
            "Transactional sender must contain exactly one valid mailbox for calendar ORGANIZER."
        )
    _display_name, mailbox = parsed[0]
    try:
        validate_email(mailbox)
    except ValidationError as error:
        raise InvalidCalendarOrganizerError(
            "Transactional sender must contain exactly one valid mailbox for calendar ORGANIZER."
        ) from error
    return mailbox


def _site_url() -> str:
    return str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")


def event_urls(event: Any) -> tuple[str, str]:
    """The absolute public detail and gated join URLs for ``event``."""

    from events.identity import canonical_detail_path

    site = _site_url()
    detail_url = f"{site}{canonical_detail_path(event)}"
    join_path = f"/events/{event.public_id}/join/online"
    return detail_url, f"{site}{join_path}"


def calendar_organizer_email() -> str:
    """The ORGANIZER mailbox for event invites (the site contact address)."""

    return normalize_calendar_organizer_email(
        getattr(settings, "SITE_CONTACT_EMAIL", "noreply@datatalks.club")
    )


def build_vevent(
    event: Any, *, attendee_email: str | None = None, method: str = "REQUEST"
) -> ICalEvent:
    """Build the single ``VEVENT`` for ``event`` (attendee audience)."""
    from events.stream_location import youtube_stream_url

    vevent = ICalEvent()
    vevent.add("summary", event.title)
    vevent.add("dtstart", event.start_datetime)
    effective_end = getattr(event, "effective_end_datetime", None)
    if effective_end is None:
        effective_end = event.end_datetime or (event.start_datetime + timedelta(hours=1))
    vevent.add("dtend", effective_end)
    vevent.add("dtstamp", timezone.now())
    vevent.add("sequence", int(getattr(event, "ics_sequence", 0) or 0))
    if method == "CANCEL":
        vevent.add("status", "CANCELLED")
    vevent.add("uid", f"event-{event.public_id}@datatalks.club")

    detail_url, join_url = event_urls(event)
    platform = getattr(event, "platform", "")
    stream_url = (
        youtube_stream_url(getattr(event, "location", "")) if platform == "custom" else None
    )
    if platform == "zoom":
        community_url = join_url
    elif stream_url:
        community_url = stream_url
    else:
        community_url = detail_url
    description = (getattr(event, "description", "") or "").strip()
    if len(description) > MAX_DESCRIPTION_CHARS:
        description = description[:MAX_DESCRIPTION_CHARS]
    if description:
        body = f"{description}\n\nJoin: {community_url}"
    else:
        body = f"Join: {community_url}"
    if stream_url:
        body = f"{body}\nEvent page: {detail_url}"
    vevent.add("description", body)
    vevent.add("url", community_url)
    location = community_url
    if not stream_url and platform != "zoom" and getattr(event, "location", ""):
        location = str(event.location).strip() or community_url
    vevent.add("location", vText(location))

    organizer_email = calendar_organizer_email()
    organizer = vCalAddress(f"mailto:{organizer_email}")
    organizer.params["cn"] = vText(
        parseaddr(getattr(settings, "DEFAULT_FROM_EMAIL", ""))[0] or organizer_email
    )
    vevent.add("organizer", organizer)
    if attendee_email:
        attendee = vCalAddress(f"mailto:{attendee_email}")
        attendee.params["cn"] = vText(attendee_email)
        attendee.params["role"] = vText("REQ-PARTICIPANT")
        attendee.params["partstat"] = vText("ACCEPTED")
        attendee.params["rsvp"] = vText("FALSE")
        vevent.add("attendee", attendee)
    return vevent


def generate_ics(
    event: Any, *, method: str = "REQUEST", attendee_email: str | None = None
) -> bytes:
    """Generate the single-event ``.ics`` invite for ``event``."""

    cal = Calendar()
    cal.add("prodid", "-//DataTalks.Club//Events//EN")
    cal.add("version", "2.0")
    cal.add("method", method)
    cal.add_component(build_vevent(event, attendee_email=attendee_email, method=method))
    content = cal.to_ical()
    return content if isinstance(content, bytes) else bytes(content)
