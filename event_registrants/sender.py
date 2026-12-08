"""Who an event registrant's mail comes from.

The free Academy sessions (``/academy/sessions/``) are Alexey's, not a course:
their registration verification, "you're registered" and reminder emails come
from Alexey (Relay sender id ``alexey`` = ``Alexey Grigorev
<alexey@datatalks.club>``, the dtc-newsletter / talk-leads convention) and
replies go to alexey@datatalks.club.  ``courses@`` is only for course mail
(t4160u).  Every other event keeps the Relay client's default sender.

A session event is one in the event series whose slug is the published
sessions page's ``calendar_slug`` -- the series
``scripts/prod/import_academy_sessions.py`` links the sessions to and
``academy.presentation.session_event_paths`` reads.
"""

from __future__ import annotations

from typing import Any

from core.ttl_cache import MonotonicTTLCache

ACADEMY_SESSIONS_SENDER_ID = "alexey"
ACADEMY_SESSIONS_REPLY_TO = "alexey@datatalks.club"

_ACADEMY_SESSIONS_SLUG_CACHE: MonotonicTTLCache[str, str] = MonotonicTTLCache(
    ttl_seconds=60.0,
    invalidated_by_labels=frozenset({"content.synceddocument", "cb_content_sync.contentsource"}),
)


def _compute_academy_sessions_series_slug() -> str:
    from academy import presentation
    from content import catalogue

    page = presentation.sessions_page_of(catalogue.academy_pages())
    if page is None:
        return ""
    return str(((page.get("data") or {}).get("series") or {}).get("calendar_slug") or "")


def academy_sessions_series_slug() -> str:
    return _ACADEMY_SESSIONS_SLUG_CACHE.get_or_compute(
        "slug", _compute_academy_sessions_series_slug
    )


def is_academy_session_event(event: Any) -> bool:
    if not getattr(event, "event_series_id", None):
        return False
    series = event.event_series
    slug = academy_sessions_series_slug()
    return bool(slug) and series.slug == slug


def mail_sender_kwargs(event: Any) -> dict[str, Any]:
    """Extra ``send_package_mail`` arguments for this event's registrant mail."""

    if not is_academy_session_event(event):
        return {}
    return {
        "sender": ACADEMY_SESSIONS_SENDER_ID,
        "extra": {"reply_to": [ACADEMY_SESSIONS_REPLY_TO]},
    }
