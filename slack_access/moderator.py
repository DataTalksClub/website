"""Client for the Moderator (slack-mod-app) join-flow ban queue (#670 W4b).

The website holds its own ``website`` client token (``MOD_API_TOKEN``) and
reaches only ``/api/v1/join-flow-bans*`` on ``MOD_API_URL``:

- ``POST /api/v1/join-flow-bans`` enqueues one item per (workspace, member,
  reason); 201 new, 200 existing, 400 invalid, 422 protected member, 503 retry.
- ``GET /api/v1/join-flow-bans/<id>`` reads the item back, including the
  confirmed Slack result (``slack_status``) and any reinstatement.
- ``POST /api/v1/join-flow-bans/<id>/reinstate`` requests reactivation of the
  same Slack account after an approved appeal; 201 or 200.

Payloads carry IDs and opaque references only, never names, emails or text.
Errors expose fixed codes; neither the token nor a response body is ever put in
an exception or a log. Unconfigured means fail closed: nothing is sent.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

import requests
from django.conf import settings

REASON = "join_flow"
ITEM_ID = re.compile(r"join-[0-9a-f]{64}\Z")
REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}\Z")
MAX_EVIDENCE_BYTES = 4096
#: (connect, read) seconds for each attempt.
TIMEOUT = (5, 15)
#: Attempts per call when Moderator answers 503 or the connection fails.
ATTEMPTS = 3
BACKOFF_SECONDS = 1.0


class ModeratorError(RuntimeError):
    """A fixed diagnostic code; never provider text, a URL or the token."""

    retryable = False

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class ModeratorNotConfigured(ModeratorError):
    def __init__(self):
        super().__init__("not_configured")


class ModeratorUnavailable(ModeratorError):
    """503, a timeout or a connection failure after the bounded retries."""

    retryable = True


class ModeratorRejected(ModeratorError):
    """A permanent answer (400, 401, 403, 404, 422 or an unexpected response)."""


def item_id(workspace_id: str, slack_user_id: str, reason: str = REASON) -> str:
    """Moderator's deterministic item ID, so the website can check what it got back."""

    raw = f"{workspace_id}|{slack_user_id}|{reason}".encode()
    return "join-" + hashlib.sha256(raw).hexdigest()


def _base_url() -> str:
    value = getattr(settings, "MOD_API_URL", "") or ""
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return ""
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or port not in (None, 443)
        or parsed.path not in ("", "/")
    ):
        return ""
    return f"https://{parsed.hostname}"


def _token() -> str:
    value = getattr(settings, "MOD_API_TOKEN", "") or ""
    if not value or any(character.isspace() for character in value) or len(value) > 512:
        return ""
    return value


def configured() -> bool:
    """Both an ``https`` origin and a token are set; otherwise nothing is sent."""

    return bool(_base_url() and _token())


def _no_pii(value: Any) -> bool:
    if isinstance(value, str):
        return "@" not in value
    return value is None or isinstance(value, bool | int | float)


def clean_evidence(evidence: Mapping[str, Any]) -> dict[str, Any]:
    """Flat facts only: scalar values, no ``@`` anywhere, at most 4 KiB."""

    flat = dict(evidence)
    if not all(isinstance(key, str) and _no_pii(key) and _no_pii(v) for key, v in flat.items()):
        raise ValueError("evidence must be flat scalar facts without an '@'")
    if len(json.dumps(flat, sort_keys=True).encode()) > MAX_EVIDENCE_BYTES:
        raise ValueError("evidence is too large")
    return flat


class ModeratorClient:
    """Bounded, redirect-free calls; the token is used only in the request header."""

    def __init__(
        self,
        *,
        request: Callable[..., Any] | None = None,
        sleep: Callable[[float], None] | None = None,
    ):
        if not configured():
            raise ModeratorNotConfigured()
        self._base = _base_url()
        self._token = _token()
        self._request = request or requests.request
        self._sleep = sleep or time.sleep

    def __repr__(self) -> str:  # Never let the token reach a traceback.
        return "ModeratorClient()"

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict:
        response = None
        for attempt in range(ATTEMPTS):
            try:
                response = self._request(
                    method,
                    f"{self._base}{path}",
                    headers={
                        "Authorization": f"Bearer {self._token}",
                        "Accept": "application/json",
                    },
                    json=body,
                    timeout=TIMEOUT,
                    allow_redirects=False,
                )
            except requests.RequestException:
                response = None
            if response is not None and response.status_code != 503:
                break
            if attempt + 1 < ATTEMPTS:
                self._sleep(BACKOFF_SECONDS * (2**attempt))
        if response is None:
            raise ModeratorUnavailable("unreachable")
        status = response.status_code
        if status == 503 or status >= 500:
            raise ModeratorUnavailable("unavailable")
        if status == 422:
            raise ModeratorRejected("protected_member")
        if status in (401, 403):
            raise ModeratorRejected("unauthorized")
        if status == 404:
            raise ModeratorRejected("not_found")
        if status not in (200, 201):
            raise ModeratorRejected("rejected")
        try:
            data = response.json()
        except ValueError:
            raise ModeratorRejected("invalid_response") from None
        if not isinstance(data, dict):
            raise ModeratorRejected("invalid_response")
        return data

    def _checked(self, data: dict, expected_id: str) -> dict:
        if data.get("id") != expected_id or data.get("kind") != "join_flow":
            raise ModeratorRejected("invalid_response")
        return data

    def enqueue(
        self,
        *,
        workspace_id: str,
        slack_user_id: str,
        website_ref: str,
        evidence: Mapping[str, Any],
    ) -> dict:
        if not REFERENCE.fullmatch(website_ref):
            raise ValueError("website_ref must be an opaque reference")
        body = {
            "workspace_id": workspace_id,
            "slack_user_id": slack_user_id,
            "reason": REASON,
            "website_ref": website_ref,
            "evidence": clean_evidence(evidence),
        }
        data = self._call("POST", "/api/v1/join-flow-bans", body)
        return self._checked(data, item_id(workspace_id, slack_user_id))

    def item(self, moderator_id: str) -> dict:
        if not ITEM_ID.fullmatch(moderator_id):
            raise ValueError("not a join-flow item ID")
        return self._checked(
            self._call("GET", f"/api/v1/join-flow-bans/{moderator_id}"), moderator_id
        )

    def reinstate(self, moderator_id: str, *, appeal_ref: str) -> dict:
        if not ITEM_ID.fullmatch(moderator_id):
            raise ValueError("not a join-flow item ID")
        if not REFERENCE.fullmatch(appeal_ref):
            raise ValueError("appeal_ref must be an opaque reference")
        data = self._call(
            "POST",
            f"/api/v1/join-flow-bans/{moderator_id}/reinstate",
            {"appeal_ref": appeal_ref},
        )
        return self._checked(data, moderator_id)
