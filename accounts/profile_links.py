"""Validation for the profile's X link (intake 2955fb98).

Account settings and the Slack profile-completion step share it, so a link
saved in one place is accepted in the other.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

X_URL_MAX = 200
_X_HOST = re.compile(r"(?:www\.|mobile\.)?(?:x|twitter)\.com")
_X_HANDLE = re.compile(r"/@?([A-Za-z0-9_]{1,15})/?")
#: Paths on x.com that are not a person's profile.
_X_RESERVED = frozenset(
    {"home", "explore", "search", "settings", "messages", "notifications", "i", "intent", "share"}
)


def clean_x_url(value: Any) -> str:
    """A normalized ``https://x.com/<handle>`` profile URL, or ``ValueError``.

    Accepts x.com and twitter.com profile links (``https``, no credentials or
    port, a single handle segment); query strings and fragments are dropped.
    """

    if not isinstance(value, str) or not value.strip():
        raise ValueError("Enter your X profile URL.")
    value = value.strip()
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ValueError("Enter a valid X profile URL.") from None
    host = (parsed.hostname or "").lower()
    match = _X_HANDLE.fullmatch(parsed.path)
    if (
        len(value) > X_URL_MAX
        or parsed.scheme != "https"
        or not _X_HOST.fullmatch(host)
        or parsed.username
        or parsed.password
        or port not in (None, 443)
        or match is None
        or match.group(1).lower() in _X_RESERVED
    ):
        raise ValueError("Enter a valid X profile URL, for example https://x.com/your_handle")
    return f"https://x.com/{match.group(1)}"
