"""The built-in context every DTC mail receives, whichever backend sends it.

Each ``email_templates/*.md`` file greets with ``{{ user_name }}`` and signs
off with ``{{ site_name }}``; ``core.mail_templates.BUILT_IN_CONTEXT`` keeps
those names out of the Relay catalog's ``required_context`` because the send
call never passes them. The package's local renderer (``ses_local``) fills
them itself, but the Relay backend sends only the delivery's stored context,
and Relay renders an unknown name as an empty string: production mail read
"Hi ," and ended with a bare "—".

``resolve_mail_context`` is the ``MAIL_CONTEXT_RESOLVER`` hook, so the
package's deliver job runs it for every delivery right before the backend
(Relay or local) sees the context. That makes it the one place the built-ins
are decided; callers keep passing only their purpose's own values.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from community_base.kernel.conf import get

#: The greeting word used when the recipient has no name on record, so
#: "Hi {{ user_name }}," reads "Hi there,".
FALLBACK_GREETING_NAME = "there"


def site_name() -> str:
    """The sign-off name, derived the same way the package renderer does."""

    return str(get("STUDIO_TITLE")).removesuffix(" Studio")


def site_url() -> str:
    return str(get("SITE_URL")).rstrip("/")


def greeting_name(user=None, *, name: object = "") -> str:
    """The name a mail greets its recipient by.

    An explicit ``name`` (an Academy signup's own name field, say) wins, then
    the account's first name, then its full name; with none of those the
    neutral fallback keeps the greeting a sentence.
    """

    text = str(name or "").strip()
    if text:
        return text
    if user is not None:
        first_name = str(getattr(user, "first_name", "") or "").strip()
        if first_name:
            return first_name
        get_full_name = getattr(user, "get_full_name", None)
        if callable(get_full_name):
            return str(get_full_name() or "").strip() or FALLBACK_GREETING_NAME
    return FALLBACK_GREETING_NAME


def resolve_mail_context(*, delivery, context: Mapping[str, Any]) -> dict[str, Any]:
    """``MAIL_CONTEXT_RESOLVER``: the purpose context plus the built-ins.

    A purpose value for a built-in name wins when it is non-empty, so a send
    that knows a better value (the digest's operator name, a signup's name)
    keeps it; an empty one never blanks the built-in. ``user_email`` is
    deliberately not added: no template prints it, and Relay already holds
    the recipient address, so copying it into every stored context would
    only duplicate personal data.
    """

    resolved = dict(context)
    supplied_name = str(resolved.get("user_name") or "").strip()
    resolved["user_name"] = supplied_name or greeting_name(delivery.recipient_user)
    if not resolved.get("site_name"):
        resolved["site_name"] = site_name()
    if not resolved.get("site_url"):
        resolved["site_url"] = site_url()
    from core.mail_templates import UNCONFIRMED_BANNER_EXEMPT_PURPOSES

    if delivery.purpose not in UNCONFIRMED_BANNER_EXEMPT_PURPOSES and not resolved.get(
        "unconfirmed_email_confirm_url"
    ):
        from accounts.services.newsletter_consent import (
            confirm_url,
            user_needs_email_confirmation,
        )

        recipient_user = delivery.recipient_user
        if user_needs_email_confirmation(recipient_user):
            resolved["unconfirmed_email_confirm_url"] = confirm_url(recipient_user)
    from event_registrants.registrant_mail import resolve_event_join_context

    resolve_event_join_context(delivery, resolved)
    from core.mail_required import refuse_incomplete

    # Last, on the context Relay would get: a send that is known to be refused
    # is stopped here and recorded, whichever path queued the delivery.
    refuse_incomplete(delivery, resolved)
    return resolved
