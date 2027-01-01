"""The ``newsletter`` action: the weekly DataTalks.Club newsletter.

The newsletter form (``/newsletter`` and every signup box that posts there)
sends a visitor through the questionnaire; the confirmation click is the
double opt-in.  Completion goes through the one newsletter pipeline the form
always used: ``core.newsletter.queue_newsletter_subscription`` stores the
address and queues the Relay call for the worker (intake 3503a4c2), and Relay
subscribes the address and sends its own welcome email.  That welcome is the
one follow-up, so the engine sends none of its own and does not push the
consent a second way (``services._apply_newsletter`` skips this action).  The
account still records the decision (``newsletter_consent.record_list_signup``,
no push), so later forms see a subscribed member and do not ask again.
``start_intent`` refuses a newsletter intent without the explicit box.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from django.urls import reverse

from ..models import PendingIntent
from ..registry import CompletionResult, HandlerBase, PageCopy

#: The page the signup came from, kept for Relay like the form always sent it.
PAGE_KEY = "page"
MAX_PAGE_LENGTH = 2048
#: The account's consent source for a newsletter-form signup.
NEWSLETTER_SOURCE = "newsletter form"


class NewsletterHandler(HandlerBase):
    kind = "newsletter"
    title = "subscribe to the DataTalks.Club newsletter"
    newsletter_is_action = True
    owns_newsletter_consent = True
    requires_confirmed_address = True

    def validate(self, context: Mapping[str, Any]) -> dict[str, Any]:
        return {}

    def page_copy(self, context: Mapping[str, Any]) -> PageCopy:
        return PageCopy(
            title="Subscribe to the DataTalks.Club newsletter",
            lede=(
                "One weekly email with community news, events and courses. "
                "Add a short bio and any links you would like to share; "
                "you can edit them later in Account settings."
            ),
            submit="Subscribe",
        )

    def complete(self, user: Any, intent: PendingIntent) -> CompletionResult:
        from accounts.services.newsletter_consent import record_list_signup
        from core.newsletter import queue_newsletter_subscription
        from core.newsletter_attribution import placement_tag

        answers = intent.answers or {}
        page = str(answers.get(PAGE_KEY) or "")[:MAX_PAGE_LENGTH]
        tag = placement_tag(answers.get("placement_tag"))
        result = queue_newsletter_subscription(intent.email_normalized, page=page, tag=tag)
        if result.ok and user is not None:
            # The account remembers the decision (later forms do not ask
            # again); Relay hears it only through the queued list call above.
            record_list_signup(user, source=NEWSLETTER_SOURCE)
        # Relay's welcome email confirms the subscription: no second email.
        return CompletionResult(url=reverse("newsletter"), message=result.message, followup=False)
