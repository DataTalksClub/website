"""The action handlers this workstream ships; W2b adds events, courses and downloads."""

from __future__ import annotations

from ..registry import register
from .newsletter import NewsletterHandler
from .slack import SlackHandler


def register_builtin_handlers() -> None:
    register(SLACK_HANDLER)
    register(NEWSLETTER_HANDLER)


SLACK_HANDLER = SlackHandler()
NEWSLETTER_HANDLER = NewsletterHandler()
