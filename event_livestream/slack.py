"""Slack delivery through Dapier's ``slack`` connection (the Au-Tomator bot).

The bot token never reaches settings or the database: Dapier mints it for one
delivery and it is dropped.  Every call goes straight to Slack's Web API,
follows no redirect and logs no body.  ``SlackError.uncertain`` separates a
provider that certainly did not post (a rejection) from an answer that never
arrived: only the second one needs the channel read back before another try.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import requests
from django.conf import settings

SLACK_API_URL = "https://slack.com/api"
_SLACK_ID = re.compile(r"[A-Z][A-Z0-9]{2,31}\Z")
_TS = re.compile(r"[0-9]{10,}\.[0-9]{1,6}\Z")
#: Slack stores a bare URL from a posted text as ``<url>`` (or ``<url|label>``).
_STORED_LINK = re.compile(r"<(https?://[^>|\s]+)(?:\|[^>]*)?>")
#: Slack error codes that no retry and no read-back can fix.
PERMANENT_CODES = frozenset(
    {
        "channel_not_found",
        "is_archived",
        "invalid_auth",
        "missing_scope",
        "not_allowed_token_type",
        "not_in_channel",
        "restricted_action",
        "team_not_found",
        "token_revoked",
        "unexpected_workspace",
        "mint_failed",
        "mint_forbidden",
        "mint_not_found",
    }
)


class SlackError(Exception):
    """A fixed diagnostic code; ``uncertain`` when the post may have landed."""

    def __init__(self, code: str, *, uncertain: bool = False, retry_after: int | None = None):
        super().__init__(code)
        self.code = code[:64]
        self.uncertain = uncertain
        # Slack's ``Retry-After`` on a 429, capped; ``None`` for every other code.
        self.retry_after = min(retry_after, 60) if retry_after else None

    @property
    def permanent(self) -> bool:
        return self.code in PERMANENT_CODES


@dataclass(frozen=True)
class Bot:
    """Who the minted token acts as: the ids Slack's ``auth.test`` reports."""

    user_id: str
    bot_id: str
    team_id: str


#: Read-back verdicts for one announcement text since a claim.
FOUND = "found"
ABSENT = "absent"
UNKNOWN = "unknown"


def configured() -> bool:
    return bool(
        settings.EVENT_LIVESTREAM_DAPIER_URL
        and settings.EVENT_LIVESTREAM_DAPIER_TOKEN
        and settings.EVENT_LIVESTREAM_SLACK_CONNECTION
    )


def _id(value: object) -> str:
    return value if isinstance(value, str) and _SLACK_ID.fullmatch(value) else ""


def bot_token() -> str:
    """Mint the connection's bot token for one delivery; never store or log it."""

    try:
        response = requests.post(
            f"{settings.EVENT_LIVESTREAM_DAPIER_URL}/api/agent/token",
            headers={"Authorization": f"Bearer {settings.EVENT_LIVESTREAM_DAPIER_TOKEN}"},
            json={
                "connection_id": settings.EVENT_LIVESTREAM_SLACK_CONNECTION,
                "agent": settings.EVENT_LIVESTREAM_DAPIER_AGENT,
            },
            timeout=30,
            allow_redirects=False,
        )
    except requests.RequestException:
        raise SlackError("mint_unreachable", uncertain=True) from None
    if response.status_code in (401, 403):
        raise SlackError("mint_forbidden")
    if response.status_code == 404:
        raise SlackError("mint_not_found")
    if response.status_code != 200:
        raise SlackError("mint_unavailable", uncertain=True)
    result: object
    try:
        result = response.json()
    except ValueError:
        result = None
    token = result.get("access_token") if isinstance(result, dict) else None
    if not isinstance(token, str) or not token.startswith("xoxb-"):
        raise SlackError("mint_failed")
    return token


def _call(token: str, method: str, **params: str | int) -> dict:
    if method not in {
        "auth.test",
        "chat.postMessage",
        "conversations.history",
        "conversations.info",
    }:
        raise SlackError("method_not_allowed")
    try:
        response = requests.post(
            f"{SLACK_API_URL}/{method}",
            headers={"Authorization": f"Bearer {token}"},
            data=params,
            timeout=15,
            allow_redirects=False,
        )
    except requests.RequestException:
        raise SlackError("transport_failed", uncertain=True) from None
    if response.status_code == 429:
        raise SlackError("ratelimited", uncertain=False, retry_after=_retry_after(response))
    if response.status_code != 200:
        raise SlackError(f"http_{response.status_code}", uncertain=response.status_code >= 500)
    result: object
    try:
        result = response.json()
    except ValueError:
        result = None
    if not isinstance(result, dict):
        raise SlackError("invalid_response", uncertain=True)
    if result.get("ok") is not True:
        # Slack answered on this call: the message was not posted.
        code = result.get("error")
        raise SlackError(
            code
            if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,40}", code)
            else "provider_rejected"
        )
    return result


def _retry_after(response: requests.Response) -> int | None:
    value = response.headers.get("Retry-After", "")
    return int(value) if value.isdecimal() else None


def bot_identity(token: str) -> Bot:
    result = _call(token, "auth.test")
    user_id, bot_id = _id(result.get("user_id")), _id(result.get("bot_id"))
    team_id = result.get("team_id") if isinstance(result.get("team_id"), str) else ""
    if not user_id or not bot_id or not team_id:
        raise SlackError("identity_unconfirmed", uncertain=True)
    return Bot(user_id, bot_id, team_id)


def channel_membership(token: str, channel: str) -> dict:
    """``conversations.info`` for the channel: its id, name and the bot's membership."""

    result = _call(token, "conversations.info", channel=channel)
    channel_info = result.get("channel")
    info: dict[str, Any] = channel_info if isinstance(channel_info, dict) else {}
    return {
        "id": info.get("id") if isinstance(info.get("id"), str) else "",
        "name": info.get("name") if isinstance(info.get("name"), str) else "",
        "is_member": info.get("is_member") is True,
    }


def access_check(channel: str) -> dict:
    """Read-only: who the bot is and whether it sits in ``channel``. No token escapes."""

    token = bot_token()
    bot = bot_identity(token)
    return {
        "bot_id": bot.bot_id,
        "user_id": bot.user_id,
        "team_id": bot.team_id,
        **channel_membership(token, channel),
    }


def post(token: str, channel: str, text: str) -> str:
    """Post as the bot with link previews on; return the message ``ts`` receipt."""

    result = _call(
        token,
        "chat.postMessage",
        channel=channel,
        text=text,
        unfurl_links="true",
        unfurl_media="true",
    )
    ts = result.get("ts")
    if result.get("channel") != channel or not isinstance(ts, str) or not _TS.fullmatch(ts):
        raise SlackError("receipt_missing", uncertain=True)
    return ts


def _same_text(stored: object, text: str) -> bool:
    """Whether a stored message is ``text``, with Slack's link wrapping undone."""

    return isinstance(stored, str) and _STORED_LINK.sub(r"\1", stored) == text


def find_receipt(
    token: str, channel: str, text: str, *, user_id: str, oldest: str
) -> tuple[str, str]:
    """Whether the bot's exact ``text`` is already in the channel since ``oldest``.

    Returns ``(FOUND, ts)``, ``(ABSENT, "")`` or ``(UNKNOWN, "")``.  Slack
    answers one page newest first; a page that is cut off (``has_more``)
    without our message leaves the verdict unknown, never absent, so nothing
    is reposted on incomplete evidence.  Slack hands a posted bare URL back
    wrapped in angle brackets, so the comparison unwraps links first.
    """

    result = _call(token, "conversations.history", channel=channel, oldest=oldest, limit=200)
    found = result.get("messages")
    messages: list[Any] = found if isinstance(found, list) else []
    for message in messages:
        if not isinstance(message, dict):
            continue
        ts = message.get("ts")
        if (
            message.get("user") == user_id
            and _same_text(message.get("text"), text)
            and isinstance(ts, str)
        ):
            return FOUND, ts
    return (UNKNOWN if result.get("has_more") is True else ABSENT), ""
