"""The one machine-to-machine boundary to Dapier's typed livestream endpoint.

Dapier owns the YouTube and Zoom credentials.  This client sends only ids and
public metadata and reads back only ids, public URLs and lifecycle words: the
endpoint never returns an ingest address, stream key or Zoom host link, and
this module never logs a response body.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import requests
from django.conf import settings

OPERATIONS = frozenset(
    {
        "status",
        "prepare",
        "start",
        "check",
        "delete",
        "thumbnail",
        "playlist",
        "retry-check",
        "retry-start",
        "recovery-check",
        "recover",
        "finish",
        "enable-recovery",
    }
)
#: Error codes that mean "not yet" rather than "broken".
WAITING_CODES = frozenset({"meeting_not_started"})
PERMANENT_CODES = frozenset(
    {
        "invalid_request",
        "forbidden",
        "not_found",
        "broadcast_finished",
        "not_configured",
        "missing_scopes",
        "unauthorized",
        "retry_ineligible",
        "retry_expired",
        "privacy_mismatch",
        "recovery_ineligible",
        "restart_rejected",
    }
)


@dataclass
class DapierError(Exception):
    code: str
    message: str
    status: int = 0

    @property
    def retryable(self) -> bool:
        return self.code not in PERMANENT_CODES

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


def configured() -> bool:
    return bool(settings.EVENT_LIVESTREAM_DAPIER_URL and settings.EVENT_LIVESTREAM_DAPIER_TOKEN)


def _safe_message(body: Any, fallback: str) -> str:
    if isinstance(body, dict) and isinstance(body.get("message"), str):
        return body["message"][:300]
    return fallback


def call(op: str, payload: dict[str, Any], *, timeout: float = 30) -> dict[str, Any]:
    """POST one typed livestream operation and return its JSON object."""

    if op not in OPERATIONS:
        raise ValueError(f"unknown livestream operation {op!r}")
    if not configured():
        raise DapierError("not_configured", "The Dapier livestream connection is not configured.")
    body = {
        "agent": settings.EVENT_LIVESTREAM_DAPIER_AGENT,
        "youtube_connection_id": settings.EVENT_LIVESTREAM_YOUTUBE_CONNECTION,
        "zoom_connection_id": settings.EVENT_LIVESTREAM_ZOOM_CONNECTION,
        **payload,
    }
    try:
        response = requests.post(
            f"{settings.EVENT_LIVESTREAM_DAPIER_URL}/api/agent/livestreams/{op}",
            headers={"Authorization": f"Bearer {settings.EVENT_LIVESTREAM_DAPIER_TOKEN}"},
            json=body,
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.RequestException as error:
        raise DapierError("dapier_unreachable", type(error).__name__) from None
    try:
        result = response.json()
    except ValueError:
        result = None
    if response.status_code != 200:
        code = result.get("error") if isinstance(result, dict) else None
        if not isinstance(code, str) or not code:
            code = {401: "unauthorized", 403: "forbidden", 404: "not_found"}.get(
                response.status_code, "dapier_error"
            )
        raise DapierError(
            code[:64],
            _safe_message(result, f"Dapier answered HTTP {response.status_code}."),
            response.status_code,
        )
    if not isinstance(result, dict):
        raise DapierError("dapier_error", "Dapier returned an unexpected answer.")
    return result
