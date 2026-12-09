"""The ``newsletter`` action: the weekly DataTalks.Club newsletter.

The engine applies the explicit, separate newsletter consent before any
handler runs (``services._apply_newsletter``): the confirmation click is the
double opt-in, recorded on the account and pushed to Relay by the durable
account-consent job after commit.  This handler only reports the outcome.
It never subscribes anyone who did not tick the box: ``start_intent``
refuses a newsletter intent without it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from django.urls import reverse

from accounts.services import newsletter_consent

from ..models import PendingIntent
from ..registry import CompletionResult

MESSAGES = {
    newsletter_consent.STATE_ACTIVE: (
        "You're subscribed to the DataTalks.Club newsletter. The next weekly issue comes "
        "to your inbox."
    ),
    newsletter_consent.STATE_PENDING: (
        "One more click: confirm the newsletter email we sent you to start the weekly "
        "DataTalks.Club newsletter."
    ),
    newsletter_consent.STATE_OFF: "Your newsletter preference is unchanged.",
}


class NewsletterHandler:
    kind = "newsletter"
    title = "subscribe to the DataTalks.Club newsletter"
    newsletter_is_action = True
    return_to_result = False

    def validate(self, context: Mapping[str, Any]) -> dict[str, Any]:
        return {}

    def complete(self, user: Any, intent: PendingIntent) -> CompletionResult:
        state = newsletter_consent.newsletter_state(user)
        return CompletionResult(url=reverse("newsletter"), message=MESSAGES[state])
