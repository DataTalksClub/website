"""Where a Join Slack entry sends a visitor: the method chooser (#670).

``/community/slack/join/`` is the one entry: a signed-out visitor picks how
to join (a member vouch, a LinkedIn post, a course code), signs in or creates
an account, and comes straight back to that method's own page. The older Join
Slack links (``/slack?join=1#join``, ``/community/slack/#join``) redirect here
with the link's own invitation or partner code, so nothing that was sent
stops working.

Each method lives on its own page (``slack_access.join_methods``): the rules
and the vouch page's sharing consent are asked there, never in one form.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from django.http import HttpResponse, HttpResponseRedirect
from django.urls import reverse

from .partner_codes import clean_partner_code

MAX_INVITE_LENGTH = 512


def join_url(query: dict[str, str] | None = None) -> str:
    """The method chooser, plus the carried link context."""

    url = reverse("slack-access:join")
    return f"{url}?{urlencode(query)}" if query else url


def join_vouch_url(query: dict[str, str] | None = None, fragment: str = "") -> str:
    """The vouch method's page: where a member invitation is redeemed."""

    url = reverse("slack-access:join-vouch")
    if query:
        url = f"{url}?{urlencode(query)}"
    return f"{url}#{fragment}" if fragment else url


def carried_query(source: Any) -> dict[str, str]:
    """The link context a Join entry carries: a member invitation, a partner code.

    Both partner spellings (``?partner=`` and the ``?code=`` alias) are kept
    as they came; an invitation is kept as an opaque string (its signature is
    checked when the request is made).
    """

    query: dict[str, str] = {}
    for key in ("invite", "partner", "code"):
        value = source.get(key)
        if not isinstance(value, str) or not value:
            continue
        if key == "invite":
            if len(value) <= MAX_INVITE_LENGTH:
                query[key] = value
        elif clean_partner_code(value):
            query[key] = value
    return query


def _private(response: HttpResponse) -> HttpResponse:
    response["Cache-Control"] = "private, no-store, max-age=0"
    response["Referrer-Policy"] = "same-origin"
    return response


def redirect_to_join(source: Any) -> HttpResponse:
    return _private(HttpResponseRedirect(join_url(carried_query(source))))
