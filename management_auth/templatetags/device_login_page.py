"""Presentation helpers for the site's /device page (dakit docs/device-login.md).

The shared ``community_base.device_login`` view hands its template one
``error`` string for two different failures: a malformed code and a code that
is not waiting for confirmation. dakit renders those differently (§4.1: a
malformed code is a single sentence under the field; §4.4: an unknown code
replaces the card body with a "Code not found" callout), so the site template
asks these helpers which failure it has and what sentence to show.
"""

from __future__ import annotations

import re
import zoneinfo
from datetime import datetime

from django import template

from management_auth.constants import DEFAULT_CREDENTIAL_LIFETIME

register = template.Library()

# Mirrors community_base/device_login/codes.py and dakit device-code.js.
USER_CODE_ALPHABET = "BCDFGHJKMNPQRSTWXZ23456789"
USER_CODE_LENGTH = 8
_SEPARATORS = re.compile(r"[\s\-‐-―−._]")
DEFAULT_TIMEZONE = "Europe/Berlin"


@register.filter
def device_code_error(raw: str | None) -> str:
    """The dakit §4.1 sentence for a malformed code ("" when it is well formed).

    Same rules and copy as ``describeUserCodeError`` in device-code.js, so the
    server-rendered sentence matches what the page says while typing.
    """
    code = _SEPARATORS.sub("", str(raw or "")).upper()
    if not code:
        return f"Enter the {USER_CODE_LENGTH}-character code shown in your terminal."
    bad = next((ch for ch in code if ch not in USER_CODE_ALPHABET), None)
    if bad is not None:
        if bad.isdigit():
            what = f"the digit “{bad}”"
        elif "A" <= bad <= "Z":
            what = f"the letter “{bad}”"
        else:
            what = f"“{bad}”"
        return f"Codes don't use {what}. Check the code in your terminal."
    if len(code) < USER_CODE_LENGTH:
        return f"Codes have {USER_CODE_LENGTH} characters. This one has {len(code)}."
    if len(code) > USER_CODE_LENGTH:
        return (
            f"Codes have {USER_CODE_LENGTH} characters. This one has {len(code)}. "
            "Check for an extra character."
        )
    return ""


@register.filter
def viewer_timezone(user) -> str:
    """The signed-in person's IANA zone, or Europe/Berlin when unset or unknown."""
    name = str(getattr(user, "preferred_timezone", "") or "").strip()
    if name:
        try:
            zoneinfo.ZoneInfo(name)
        except (zoneinfo.ZoneInfoNotFoundError, ValueError):
            return DEFAULT_TIMEZONE
        return name
    return DEFAULT_TIMEZONE


@register.filter
def minutes_ago(moment: datetime | None, now: datetime | None) -> str:
    """Relative start time for the review facts: "just now" or "3 min ago"."""
    if moment is None or now is None:
        return ""
    minutes = max(0, int((now - moment).total_seconds() // 60))
    return "just now" if minutes == 0 else f"{minutes} min ago"


@register.filter
def epoch_ms(moment: datetime | None) -> int:
    """Milliseconds since the epoch, for the server-clock countdown."""
    return int(moment.timestamp() * 1000) if moment is not None else 0


@register.simple_tag
def device_credential_days() -> int:
    """How long an approved CLI credential lives, for the review lede."""
    return DEFAULT_CREDENTIAL_LIFETIME.days
