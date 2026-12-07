"""A synthetic Relay contacts scope: `.invalid` host, patched transport, inline jobs."""

from typing import Any
from unittest.mock import Mock

from django.conf import settings

RELAY_SETTINGS = {
    **settings.COMMUNITY_BASE,
    "JOBS_BACKEND": "sync",
    "MAIL_BACKEND": "memory",
    "RELAY_BASE_URL": "https://relay.example.invalid",
    "RELAY_API_KEY": "synthetic-contacts-key",
}
# The `dtc-newsletter` client's own key (settings.RELAY_NEWSLETTER_API_KEY);
# every newsletter push must carry it, never the site's RELAY_API_KEY.
NEWSLETTER_KEY = "synthetic-newsletter-key"
TRANSPORT = "community_base.mail.relay.RequestsTransport.request"
CONTACTS_URL = "https://relay.example.invalid/api/contacts"
UNSUBSCRIBE_URL = "https://relay.example.invalid/api/subscriptions/unsubscribe"
PREFERENCES_URL = "https://relay.example.invalid/api/contacts/preferences"
# What ``relay_opt_out_reason`` reads before a consent push: no opt-out.
NO_OPT_OUT = {
    "global_unsubscribed": False,
    "suppressed": False,
    "suppression_reasons": [],
    "audience_unsubscribed": False,
    "client_unsubscribed": False,
    "categories": [],
}

_CONTACT: dict[str, Any] = {
    "contact_id": 19,
    "exists": True,
    "verified": True,
    "verified_at": None,
    "email_validation": {"status": "externally_validated"},
    "global_unsubscribed": False,
    "hard_bounced": False,
    "complained": False,
    "audience": {"status": "subscribed"},
    "client": {"status": "subscribed"},
    "can_send_marketing": True,
    "can_send_transactional": True,
    "tags": [],
}


def relay_reply(method, url, **kwargs):
    """Answer like Relay for the two endpoints the site calls."""

    response = Mock(status_code=200)
    body: dict[str, Any]
    if url == PREFERENCES_URL:
        body = NO_OPT_OUT
    elif url == UNSUBSCRIBE_URL:
        body = {**_CONTACT, "audience": {"status": "unsubscribed"}, "scope": "audience"}
        body.pop("tags")
    else:
        body = _CONTACT
    response.json.return_value = body
    return response


def relay_keys(request_mock):
    """The bearer key of every Relay request made."""

    return {call.kwargs["headers"]["Authorization"] for call in request_mock.call_args_list}


def relay_calls(request_mock):
    """(url, json payload) for every Relay write made.

    The opt-out read before each consent push (``PREFERENCES_URL``) is left
    out; ``relay_reads`` lists it.
    """

    return [
        (call.args[1], call.kwargs.get("json"))
        for call in request_mock.call_args_list
        if call.args[1] != PREFERENCES_URL
    ]


def relay_reads(request_mock):
    return [call.args[1] for call in request_mock.call_args_list if call.args[1] == PREFERENCES_URL]
