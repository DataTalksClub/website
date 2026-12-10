"""The action-handler registry every onboarding signup goes through.

Each action kind (``slack``, ``newsletter``, and later ``event``, ``course``,
``download``, ``partner``) registers one handler:

* ``validate(context) -> dict`` cleans the opaque context when the intent is
  created (raise ``django.core.exceptions.ValidationError`` to refuse it);
* ``complete(user, intent) -> CompletionResult`` performs the action once the
  email is confirmed (or at once for a verified member) and says where the
  visitor goes next and what to tell them.  It runs inside the engine's
  transaction and is called at most once per intent.

Handlers live with the domain they act on (W2b adds events, courses and
downloads); the engine never imports a domain's views.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from .models import PendingIntent

#: The action kinds the engine knows about.  Only registered kinds can start.
KNOWN_ACTIONS = ("slack", "newsletter", "event", "course", "download", "partner")


@dataclass(frozen=True)
class CompletionResult:
    """Where a completed action sends the visitor, and what it tells them."""

    url: str
    message: str


class ActionHandler(Protocol):
    #: The registry key, one of ``KNOWN_ACTIONS``.
    kind: str
    #: What the visitor asked for, completing "Confirm your email to ...".
    title: str
    #: Whether the questionnaire's separate newsletter box is the action itself.
    newsletter_is_action: bool
    #: Whether a signed-in owner goes straight to ``CompletionResult.url``
    #: (direct Slack visitors return to their request) instead of the
    #: onboarding result page.
    return_to_result: bool

    def validate(self, context: Mapping[str, Any]) -> dict[str, Any]: ...

    def complete(self, user: Any, intent: PendingIntent) -> CompletionResult: ...


_HANDLERS: dict[str, ActionHandler] = {}


def register(handler: ActionHandler) -> ActionHandler:
    if handler.kind not in KNOWN_ACTIONS:
        raise ValueError(f"unknown onboarding action {handler.kind!r}")
    existing = _HANDLERS.get(handler.kind)
    if existing is not None and existing is not handler:
        raise ValueError(f"onboarding action {handler.kind!r} is already registered")
    _HANDLERS[handler.kind] = handler
    return handler


def get_handler(kind: str) -> ActionHandler | None:
    return _HANDLERS.get(kind)


def registered_kinds() -> tuple[str, ...]:
    return tuple(kind for kind in KNOWN_ACTIONS if kind in _HANDLERS)
