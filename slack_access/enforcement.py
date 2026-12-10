"""Enforcement hook for confirmed outside-flow Slack joins (#670 W4b).

``joins.ingest`` calls ``enqueue`` at most once per join, only in enforce mode,
only for a confirmed outside-flow join whose Slack ``event_time`` is at or after
the enforcement cutover, and never for a baseline member. This release is
observation-only: the hook is a no-op. W4b replaces it with the idempotent
Moderator join-flow ban item, the confirmed Slack result, the single suspension
email and the appeal route.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

#: False until W4b connects the Moderator ban queue and suspension email. While it
#: is False, ``enforce`` cannot be selected and ingestion stays observation-only.
CONNECTED = False
NOT_CONNECTED_MESSAGE = (
    "Enforcement is not connected yet: the Moderator ban queue and suspension email "
    "arrive in a later release. Join checks stay in observation mode."
)


class EnforcementNotConnected(RuntimeError):
    """``enforce`` was requested before W4b connected real enforcement."""


if TYPE_CHECKING:
    from .models import MemberJoinEvent


def enqueue(join: MemberJoinEvent) -> None:
    """No-op until W4b: nothing is sent to Moderator and no email is recorded."""

    del join
