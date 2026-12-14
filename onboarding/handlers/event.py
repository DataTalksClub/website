"""The ``event`` action: a seat at a DataTalks.Club event.

The event page's form (``content.public_views.event_register``) applies the
event's own gates first -- open for registration, the referral rule, a valid
address, the required newsletter box -- and carries its answers here.  The
seat itself is taken by the one seat service, ``events.registration.register_seat``,
once the address is confirmed: the engine's click confirmed it, so the seat
is confirmed at once and the event's own "you're registered" email (date,
calendar link, the private Zoom link, the Slack button) is the one follow-up.
The rules are checked again here, because time passes between the form and
the click: a closed event or a referral rule the account does not meet takes
no seat.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from django.core.exceptions import ValidationError

from core.request_cache import memoized

from ..models import PendingIntent
from ..registry import CompletionResult, HandlerBase, PageCopy

EVENT_KEY = "event"
#: Marks a refusal reached from the emailed link: the event card adds that the
#: address is confirmed (``core.page_cache.QUERY_READ_KEYS`` lets it through).
CONFIRMED_QUERY = "confirmed=email"


def _event(context: Mapping[str, Any], *, fresh: bool = False) -> Any:
    from community_base.events.models import Event

    from core.request_cache import current_memo

    raw = context.get(EVENT_KEY)
    if not isinstance(raw, str) or not raw.isdigit():
        raise ValidationError("Choose an event to register for.")
    event_id = int(raw)

    def load() -> Event | None:
        return Event.objects.select_related("operator_config").filter(pk=event_id).first()

    if fresh:
        memo = current_memo()
        fresh_key = ("onboarding.event.fresh", event_id)
        if memo is not None and fresh_key in memo:
            event = memo.pop(fresh_key)
        else:
            event = load()
    else:
        event = memoized(("onboarding.event", event_id), load)
    if event is None:
        raise ValidationError("This event is not available.")
    return event


class EventHandler(HandlerBase):
    kind = "event"
    title = "register for a DataTalks.Club event"
    return_to_result = True
    result_label = "Open the event page"
    requires_context = True
    requires_confirmed_address = True

    def validate(self, context: Mapping[str, Any]) -> dict[str, Any]:
        from events.lifecycle import accepts_registrations

        event = _event(context)
        if not accepts_registrations(event):
            raise ValidationError("Registration for this event has closed.")
        return {EVENT_KEY: str(event.pk)}

    def describe(self, context: Mapping[str, Any]) -> str:
        return f"register for {_event(context).title}"

    def page_copy(self, context: Mapping[str, Any]) -> PageCopy:
        return PageCopy(
            title=f"Register for {_event(context).title}",
            lede=(
                "Add a short bio and any links you would like to share, then confirm your "
                "email and your seat is saved. You can edit them later in Account settings."
            ),
            submit="Register",
        )

    def prepare(self, intent: PendingIntent) -> None:
        from core.request_cache import current_memo
        from events.registration_rules import referral_rule

        memo = current_memo()
        if memo is None:
            return
        raw = (intent.context or {}).get(EVENT_KEY)
        if not isinstance(raw, str) or not raw.isdigit():
            return
        event_id = int(raw)
        fresh_key = ("onboarding.event.fresh", event_id)
        if fresh_key not in memo:
            cached_key = ("onboarding.event", event_id)
            if cached_key in memo:
                event = memo[cached_key]
            else:
                from community_base.events.models import Event

                event = Event.objects.select_related("operator_config").filter(pk=event_id).first()
                if event is not None:
                    memo[cached_key] = event
            memo[fresh_key] = event
        else:
            event = memo[fresh_key]
        if event is not None:
            referral_rule(event)

    def complete(self, user: Any, intent: PendingIntent) -> CompletionResult:
        from events.identity import canonical_detail_path
        from events.lifecycle import accepts_registrations
        from events.registration import register_seat
        from events.registration_rules import may_register

        event = _event(intent.context or {}, fresh=True)
        page = canonical_detail_path(event)
        if not accepts_registrations(event):
            return CompletionResult(
                url=f"{page}?registered=closed&{CONFIRMED_QUERY}",
                message=f"Registration for {event.title} has closed, so no seat was saved.",
            )
        if not may_register(user, event):
            return CompletionResult(
                url=f"{page}?registered=not_eligible&{CONFIRMED_QUERY}",
                message=(
                    f"{event.title} has a registration rule your account does not meet yet. "
                    "The event page explains it."
                ),
            )
        answers = intent.answers or {}
        sponsor = answers.get("sponsor_sharing_consent")
        seat = register_seat(
            event,
            account=user,
            email=intent.email_normalized,
            display_name=str(
                answers.get("display_name") or user.get_full_name() or user.username or ""
            ),
            newsletter_consent=intent.newsletter_consent,
            company=str(answers.get("company") or ""),
            sponsor_consent=sponsor if isinstance(sponsor, bool) else None,
            # The engine applied the account's newsletter consent already.
            member_newsletter_opt_in=False,
            defer_confirmed_mail=True,
        )
        if seat.confirmed_now:
            # The event's own "you're registered" email is the one follow-up.
            return CompletionResult(
                url=f"{page}?registered=ok",
                message=f"You're registered for {event.title}. We emailed you the details.",
                followup=False,
            )
        if seat.confirmed:
            return CompletionResult(
                url=f"{page}?registered=ok",
                message=f"You're already registered for {event.title}.",
            )
        # Only a member whose address is still unconfirmed gets here: the
        # seat's own confirmation email is the next step.
        return CompletionResult(
            url=page,
            message=f"Check your email to confirm your seat at {event.title}.",
            followup=False,
        )
