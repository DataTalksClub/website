"""Bounded, read-only Slack roster client; credentials and profiles stay in memory."""

import re
import time
from dataclasses import dataclass, field
from datetime import datetime

import requests

SLACK_ID = re.compile(r"[UW][A-Z0-9]{5,31}\Z")
ERROR_CODES = frozenset(
    {
        "account_inactive",
        "invalid_auth",
        "missing_scope",
        "not_authed",
        "token_expired",
        "token_revoked",
        "not_allowed_token_type",
        "ratelimited",
        "access_denied",
    }
)


class SlackReadError(RuntimeError):
    """Only fixed diagnostic codes escape the provider boundary."""


@dataclass(frozen=True)
class SlackMember:
    slack_user_id: str
    email: str = field(default="", repr=False)
    inviter_slack_id: str = ""
    joined_at: datetime | None = None


ACTIVE = "active"
DEACTIVATED = "deactivated"


@dataclass(frozen=True)
class RosterAccount:
    member: SlackMember
    state: str


@dataclass(frozen=True)
class RosterExport:
    """A complete in-memory roster; it exists only after every page was read."""

    workspace_id: str
    accounts: list[RosterAccount]
    excluded: dict[str, int]


class SlackReadClient:
    """Expose no write methods, follow no redirects, and verify workspace identity."""

    def __init__(self, token: str, team_id: str = ""):
        if not token or not team_id:
            raise SlackReadError("missing_configuration")
        self._token = token
        self._team_id = team_id

    def _call(self, method: str, **parameters: str | int) -> dict:
        if method not in {"auth.test", "users.list", "users.info", "users.lookupByEmail"}:
            raise SlackReadError("method_not_allowed")
        single_lookup = method in {"users.info", "users.lookupByEmail"}
        try:
            for attempt in range(3):
                response = requests.post(
                    f"https://slack.com/api/{method}",
                    headers={"Authorization": f"Bearer {self._token}"},
                    data=parameters,
                    timeout=(3, 5) if single_lookup else 30,
                    allow_redirects=False,
                )
                if response.status_code != 429 or single_lookup:
                    break
                delay = response.headers.get("Retry-After", "")
                if not delay.isdecimal() or not 1 <= int(delay) <= 60 or attempt == 2:
                    raise SlackReadError("ratelimited")
                time.sleep(int(delay))
            if response.status_code == 429:
                raise SlackReadError("ratelimited")
            if response.status_code != 200:
                raise SlackReadError("http_failed")
            result = response.json()
        except SlackReadError:
            raise
        except Exception:
            raise SlackReadError("transport_failed") from None
        if not isinstance(result, dict):
            raise SlackReadError("invalid_response")
        if result.get("ok") is not True:
            code = result.get("error")
            if method == "users.lookupByEmail" and code == "users_not_found":
                return {}
            raise SlackReadError(
                code if isinstance(code, str) and code in ERROR_CODES else "provider_rejected"
            )
        return result

    def pending_invitation(self, email: str) -> bool:
        """Check Slack's live invitation flag for the exact workspace and address."""
        result = self._call("users.lookupByEmail", email=email)
        if not result:
            return False
        row = result.get("user")
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("deleted"), bool)
            or not isinstance(row.get("is_invited_user", False), bool)
        ):
            raise SlackReadError("invalid_response")
        if (row.get("team_id") or row.get("team")) != self._team_id:
            raise SlackReadError("unexpected_workspace")
        member = self._human(row)
        if member is None or member.email.casefold() != email.casefold():
            raise SlackReadError("invalid_response")
        return (
            row.get("is_invited_user") is True
            and not row["deleted"]
            and not any(row.get(key) for key in ("is_stranger", "is_bot", "is_app_user"))
        )

    def member_status(self, workspace_id: str, user_id: str) -> str:
        """Read the exact member's Slack state with the roster credential."""
        if workspace_id != self._team_id:
            raise SlackReadError("unexpected_workspace")
        if not SLACK_ID.fullmatch(user_id):
            raise SlackReadError("invalid_member")
        user = self._call("users.info", user=user_id).get("user")
        if (
            not isinstance(user, dict)
            or user.get("id") != user_id
            or user.get("team_id") != workspace_id
            or not isinstance(user.get("deleted"), bool)
        ):
            raise SlackReadError("invalid_response")
        return DEACTIVATED if user["deleted"] else ACTIVE

    def _rows(self):
        """Yield every ``users.list`` row of this workspace, or raise.

        The generator ends normally only after the final page, so a caller that
        collects it either holds the complete roster or receives ``SlackReadError``.
        """
        identity = self._call("auth.test")
        if identity.get("team_id") != self._team_id:
            raise SlackReadError("unexpected_workspace")
        cursor = ""
        seen_cursors: set[str] = set()
        rows_seen = 0
        # Stay below Slack's documented 1000 row maximum. The larger page size matters
        # for a large workspace subject to the Tier 2 per-minute request allowance.
        started_at = time.monotonic()
        for _ in range(1000):
            if time.monotonic() - started_at > 1800:
                raise SlackReadError("pagination_timeout")
            page = self._call("users.list", limit=999, cursor=cursor, team_id=self._team_id)
            rows = page.get("members")
            if not isinstance(rows, list):
                raise SlackReadError("invalid_response")
            for row in rows:
                if not isinstance(row, dict):
                    raise SlackReadError("invalid_response")
                rows_seen += 1
                if rows_seen > 400000:
                    raise SlackReadError("pagination_limit")
                yield row
            metadata = page.get("response_metadata") or {}
            if not isinstance(metadata, dict):
                raise SlackReadError("invalid_response")
            cursor = metadata.get("next_cursor") or ""
            if not isinstance(cursor, str) or len(cursor) > 2048:
                raise SlackReadError("invalid_response")
            if not cursor:
                if page.get("has_more"):
                    raise SlackReadError("incomplete_pagination")
                return
            if cursor in seen_cursors:
                raise SlackReadError("pagination_loop")
            seen_cursors.add(cursor)
        raise SlackReadError("pagination_limit")

    def _human(self, row: dict) -> SlackMember | None:
        """Validate one human row; ``None`` for a row of another workspace."""
        user_id = row.get("id")
        if not isinstance(user_id, str) or not SLACK_ID.fullmatch(user_id):
            raise SlackReadError("invalid_response")
        row_team = row.get("team_id") or row.get("team")
        if row_team and row_team != self._team_id:
            return None
        profile = row.get("profile") or {}
        if not isinstance(profile, dict):
            raise SlackReadError("invalid_response")
        email = profile.get("email") or ""
        if not isinstance(email, str) or len(email) > 254:
            raise SlackReadError("invalid_response")
        # Documented guest provenance only. A channel inviter is not a workspace inviter.
        inviter = profile.get("guest_invited_by") or ""
        if not isinstance(inviter, str) or (inviter and not SLACK_ID.fullmatch(inviter)):
            raise SlackReadError("invalid_response")
        return SlackMember(user_id, email, inviter)

    def members(self) -> list[SlackMember]:
        """Current active human members only (the join monitor's view)."""
        members: dict[str, SlackMember] = {}
        for row in self._rows():
            if (
                any(
                    row.get(key)
                    for key in (
                        "deleted",
                        "is_bot",
                        "is_app_user",
                        "is_invited_user",
                        "is_stranger",
                    )
                )
                or row.get("id") == "USLACKBOT"
            ):
                continue
            member = self._human(row)
            if member is None:
                continue
            members[member.slack_user_id] = member
            if len(members) > 200000:
                raise SlackReadError("pagination_limit")
        return list(members.values())

    def roster(self) -> RosterExport:
        """Every human account of the workspace with its active/deactivated state.

        Unlike ``members``, deactivated (``deleted``) humans are kept so a baseline
        preserves suspensions. Bots, apps, Slackbot, invited-but-not-joined accounts,
        strangers and other-workspace rows are excluded and only counted.
        """
        accounts: dict[str, RosterAccount] = {}
        excluded = {"bots": 0, "invited": 0, "strangers": 0, "other_workspace": 0}
        for row in self._rows():
            if row.get("is_bot") or row.get("is_app_user") or row.get("id") == "USLACKBOT":
                excluded["bots"] += 1
                continue
            if row.get("is_invited_user"):
                excluded["invited"] += 1
                continue
            if row.get("is_stranger"):
                excluded["strangers"] += 1
                continue
            member = self._human(row)
            if member is None:
                excluded["other_workspace"] += 1
                continue
            accounts[member.slack_user_id] = RosterAccount(
                member, DEACTIVATED if row.get("deleted") else ACTIVE
            )
            if len(accounts) > 200000:
                raise SlackReadError("pagination_limit")
        return RosterExport(self._team_id, list(accounts.values()), excluded)
