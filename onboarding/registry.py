"""The action-handler registry every onboarding signup goes through.

Each action kind (``slack``, ``newsletter``, ``event``, ``series``, ``course``,
``download``, and later ``partner``) registers one handler:

* ``validate(context) -> dict`` cleans the opaque context when the intent is
  created (raise ``django.core.exceptions.ValidationError`` to refuse it);
* ``complete(user, intent) -> CompletionResult`` performs the action once the
  email is confirmed (or at once for a verified member) and says where the
  visitor goes next and what to tell them.  It runs inside the engine's
  transaction and is called at most once per intent.

Handlers are thin adapters over the owning domain's own signup service (the
Slack request, the event seat, the course registration, the worksheet, the
newsletter's queued Relay call); the engine never imports a domain's views.
``HandlerBase`` holds the defaults every handler shares.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from django.http import HttpRequest

    from .models import PendingIntent

#: The action kinds the engine knows about.  Only registered kinds can start.
KNOWN_ACTIONS = ("slack", "newsletter", "event", "series", "course", "download", "partner")


@dataclass(frozen=True)
class CompletionResult:
    """Where a completed action sends the visitor, and what it tells them.

    ``followup`` is whether the engine sends its own follow-up email
    (``onboarding-completed``).  A handler whose domain already sent the one
    confirmation of the action -- the event's "you're registered" with the
    Zoom link, the course's "you're registered", the newsletter's welcome
    from Relay -- returns ``False``, so the visitor gets exactly one email.
    """

    url: str
    message: str
    followup: bool = True


@dataclass(frozen=True)
class PageCopy:
    """The questionnaire's heading, lede and submit button for one action."""

    title: str
    lede: str
    submit: str


class ActionHandler(Protocol):
    #: The registry key, one of ``KNOWN_ACTIONS``.
    kind: str
    #: What the visitor asked for, completing "Confirm your email to ...".
    title: str
    #: Whether the questionnaire's separate newsletter box is the action itself.
    newsletter_is_action: bool
    #: The handler records the newsletter consent itself through its own one
    #: Relay pipeline (the newsletter list signup, the download's interest
    #: signup); the engine then applies no account consent of its own.
    owns_newsletter_consent: bool
    #: Whether a signed-in owner goes straight to ``CompletionResult.url``
    #: (direct Slack visitors return to their request, a registration to its
    #: event or course page) instead of the onboarding result page.
    return_to_result: bool
    #: The result page's link to ``CompletionResult.url``; "" draws none.
    result_label: str
    #: The action needs a context (an event, a course, a worksheet) that only
    #: the domain's own form supplies; a bare ``/onboarding/<kind>/`` is a 404.
    requires_context: bool
    #: A signed-in member completes at once only when the address itself is
    #: confirmed (``courses.services.email_verification``), the first-touch
    #: rule for events, courses and downloads; otherwise the member's own
    #: address gets the onboarding link first.
    requires_confirmed_address: bool

    def validate(self, context: Mapping[str, Any]) -> dict[str, Any]: ...

    def complete(self, user: Any, intent: PendingIntent) -> CompletionResult: ...

    def describe(self, context: Mapping[str, Any]) -> str: ...

    def page_copy(self, context: Mapping[str, Any]) -> PageCopy: ...

    def on_finish(self, request: HttpRequest, intent: PendingIntent) -> None: ...

    def prepare(self, intent: PendingIntent) -> None: ...


class HandlerBase:
    """Defaults shared by the handlers; each one overrides what differs."""

    kind = ""
    title = ""
    newsletter_is_action = False
    owns_newsletter_consent = False
    return_to_result = False
    result_label = ""
    requires_context = False
    requires_confirmed_address = False

    def describe(self, context: Mapping[str, Any]) -> str:
        """``title`` for this context ("register for <event title>")."""

        return self.title

    def page_copy(self, context: Mapping[str, Any]) -> PageCopy:
        return PageCopy(
            title=self.describe(context)[:1].upper() + self.describe(context)[1:],
            lede=GENERAL_LEDE,
            submit="Continue",
        )

    def on_finish(self, request: HttpRequest, intent: PendingIntent) -> None:
        """Leave what the result page needs in this browser's session."""

    def prepare(self, intent: PendingIntent) -> None:
        """Read what ``complete`` needs before the engine's transaction opens.

        Reads here go to the standby (the confirm route reads it until its
        first write); a handler memoises them for the request, so ``complete``
        inside the transaction does not repeat them on the primary.
        """


#: The questionnaire's intro under a heading that says nothing about the
#: profile step (intake 2955fb98); ``slack_access.forms`` has the Slack
#: request's own wording.
GENERAL_LEDE = (
    "Add a short bio and any links you would like to share. "
    "You can edit them later in Account settings."
)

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
