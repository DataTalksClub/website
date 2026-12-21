"""Submit-only Relay client helpers for bulk campaigns and status reads."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any
from urllib.parse import quote

import requests
from community_base.jobs.models import JobIntent
from community_base.jobs.runner import (
    DEFAULT_LEASE_SECONDS,
    RetryableJobError,
    validate_error_code,
)
from community_base.kernel.conf import get as get_cb_setting
from community_base.kernel.context import current_job_id
from django.utils import timezone

from core import worker_healthcheck
from core.relay_diagnostics import _extract_relay_error_details, record_request_failure

logger = logging.getLogger(__name__)

DEFAULT_AUDIENCE = "datatalksclub"
DEFAULT_TIMEOUT_SECONDS = 30.0
# Relay creates every message of a transient list inside the one request, about
# 0.1 s per member, so a cohort-sized list outlasts the default wait: 281
# members took 32 s and 406 raised ReadTimeout although Relay kept all of them
# (2026-12-18). The list stays one request (Relay client contract: no client
# batch chunker); the wait is sized for the largest realistic list instead.
TRANSIENT_SUBMIT_TIMEOUT_SECONDS = 120.0
TRANSIENT_SEND_PATH = "/api/transient-recipient-lists/transactional-send"
# CloudFront cuts origin responses at 30 s (HTTP 504) while Relay continues
# creating the batch inside one atomic transaction (900 members took 123.6 s
# and 1,036 took 111.5 s on 2026-12-21). Polling the lightweight aggregate
# batch readback confirms the commit without re-POSTing into our own Contact
# row locks, and one in-process lock keeps concurrent cohort reminders/scores
# from colliding on Relay's lock_timeout (HTTP 409 database_lock_timeout).
TRANSIENT_READBACK_POLL_SECONDS = 5.0
TRANSIENT_READBACK_WAIT_SECONDS = 180.0
TRANSIENT_LOCK_RETRY_ATTEMPTS = 5
TRANSIENT_LOCK_RETRY_DELAY_SECONDS = 30.0
TRANSIENT_KEEPALIVE_SLICE_SECONDS = 10.0
TRANSIENT_MUTEX_MAX_WAIT_SECONDS = 600.0

_TRANSIENT_SUBMIT_LOCK = threading.Lock()
_sleep: Callable[[float], None] = time.sleep
_monotonic: Callable[[], float] = time.monotonic


class RelayCampaignError(RuntimeError):
    """Raised when a submit-only Relay request is rejected or unconfigured."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        relay_code: str | None = None,
        fields: dict[str, Any] | None = None,
        has_document: bool = False,
        response: Any = None,
    ) -> None:
        RuntimeError.__init__(self, message)
        self.status_code = status_code
        self.relay_code = relay_code
        self.fields = fields
        self.has_document = has_document
        self.response = response


class RelayTransientCampaignError(RelayCampaignError, RetryableJobError):
    """A retryable Relay bulk failure carrying a specific durable-job error code."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "relay_http_error",
        status_code: int | None = None,
        relay_code: str | None = None,
        fields: dict[str, Any] | None = None,
        has_document: bool = False,
        ambiguous_in_flight: bool = False,
        response: Any = None,
    ) -> None:
        self.code = validate_error_code(code)
        RelayCampaignError.__init__(
            self,
            message,
            status_code=status_code,
            relay_code=relay_code,
            fields=fields,
            has_document=has_document,
            response=response,
        )
        self.ambiguous_in_flight = ambiguous_in_flight


def _keep_worker_alive() -> None:
    """Keep the worker liveness file and active durable-job lease fresh during long bulk waits."""
    if worker_healthcheck.HEARTBEAT_FILE.exists():
        try:
            worker_healthcheck.touch_worker_heartbeat()
        except OSError:
            pass
    job_id = current_job_id()
    if not job_id:
        return
    try:
        now = timezone.now()
        JobIntent.objects.filter(
            id=job_id,
            status=JobIntent.Status.RUNNING,
            lease_expires_at__gt=now,
        ).update(
            lease_expires_at=now + timedelta(seconds=DEFAULT_LEASE_SECONDS),
            updated_at=now,
        )
    except Exception:
        pass


def _sleep_with_keepalive(seconds: float) -> None:
    remaining = max(0.0, seconds)
    while remaining > 0:
        _keep_worker_alive()
        step = min(TRANSIENT_KEEPALIVE_SLICE_SECONDS, remaining)
        _sleep(step)
        remaining -= step
    _keep_worker_alive()


@contextmanager
def _acquire_transient_submit_lock() -> Iterator[None]:
    """Serialize in-process transient submissions so overlapping cohorts never lock-collide."""
    max_slices = max(1, int(TRANSIENT_MUTEX_MAX_WAIT_SECONDS // TRANSIENT_KEEPALIVE_SLICE_SECONDS))
    deadline = _monotonic() + TRANSIENT_MUTEX_MAX_WAIT_SECONDS
    acquired = _TRANSIENT_SUBMIT_LOCK.acquire(blocking=False)
    slices = 0
    while not acquired and slices < max_slices and _monotonic() < deadline:
        _keep_worker_alive()
        acquired = _TRANSIENT_SUBMIT_LOCK.acquire(timeout=TRANSIENT_KEEPALIVE_SLICE_SECONDS)
        slices += 1
    if not acquired:
        raise RelayTransientCampaignError(
            "Timed out waiting for in-process Relay transient batch lock",
            code="relay_lock_timeout",
        )
    try:
        _keep_worker_alive()
        yield
    finally:
        _TRANSIENT_SUBMIT_LOCK.release()


def _relay_config() -> tuple[str, str]:
    base_url = str(get_cb_setting("RELAY_BASE_URL") or "").strip().rstrip("/")
    api_key = str(get_cb_setting("RELAY_API_KEY") or "").strip()
    return base_url, api_key


def _parse_error_response(
    response: Any,
) -> tuple[dict[str, Any] | None, str | None, dict[str, Any] | None]:
    document: dict[str, Any] | None = None
    if getattr(response, "content", None):
        try:
            parsed = response.json()
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            document = parsed
    relay_code, fields = _extract_relay_error_details(document)
    return document, relay_code, fields


def _record_post_failure(path: str, payload: dict[str, Any], error: RelayCampaignError) -> None:
    record_request_failure(
        method="POST",
        path=path,
        payload=payload,
        exc=error,
        response=error.response,
        relay_code=error.relay_code,
        fields=error.fields,
        has_document=error.has_document,
    )


def _relay_request(
    method: str,
    path: str,
    *,
    payload: dict[str, Any] | None = None,
    session: Any = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    base_url, api_key = _relay_config()
    if not base_url or not api_key:
        raise RelayCampaignError("RELAY_BASE_URL and RELAY_API_KEY must be configured")

    http = session or requests
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    try:
        response = http.request(
            method,
            f"{base_url}{path}",
            json=payload,
            headers=headers,
            timeout=timeout,
        )
    except requests.RequestException as exc:
        code = "relay_timeout" if isinstance(exc, requests.Timeout) else "relay_transport_error"
        raise RelayTransientCampaignError(
            f"Relay {method} {path} failed: {type(exc).__name__}",
            code=code,
            ambiguous_in_flight=(method == "POST"),
            response=getattr(exc, "response", None),
        ) from exc

    if response.status_code >= 400:
        document, relay_code, fields = _parse_error_response(response)
        text_preview = str(getattr(response, "text", "") or "")[:200]
        message = f"Relay {method} {path} returned HTTP {response.status_code}: {text_preview}"
        if response.status_code == 409 and relay_code == "database_lock_timeout":
            raise RelayTransientCampaignError(
                message,
                code="relay_lock_timeout",
                status_code=409,
                relay_code=relay_code,
                fields=fields,
                has_document=True,
                response=response,
            )
        if response.status_code in {502, 503, 504, 524} or (
            response.status_code == 403 and document is None
        ):
            if relay_code == "database_statement_timeout":
                error_code = "relay_statement_timeout"
            elif response.status_code in {504, 524}:
                error_code = "relay_gateway_timeout"
            elif response.status_code in {502, 503}:
                error_code = "relay_unavailable"
            else:
                error_code = "relay_http_error"
            ambiguous = (
                method == "POST"
                and response.status_code in {502, 504, 524}
                and relay_code != "database_statement_timeout"
            )
            raise RelayTransientCampaignError(
                message,
                code=error_code,
                status_code=response.status_code,
                relay_code=relay_code,
                fields=fields,
                has_document=(document is not None),
                ambiguous_in_flight=ambiguous,
                response=response,
            )
        raise RelayCampaignError(
            message,
            status_code=response.status_code,
            relay_code=relay_code,
            fields=fields,
            has_document=(document is not None),
            response=response,
        )
    result = response.json() if response.content else {}
    return result if isinstance(result, dict) else {}


def submit_campaign(
    external_key: str,
    *,
    subject: str,
    template_key: str,
    recipients: list[dict[str, Any]],
    context: dict[str, Any] | None = None,
    category_tag: str = "",
    sender_id: str = "",
    audience: str = DEFAULT_AUDIENCE,
    allow_unverified: bool = False,
    session: Any = None,
) -> dict[str, Any]:
    """Submit a campaign and all recipients in ONE request to Relay."""
    payload: dict[str, Any] = {
        "audience": audience,
        "subject": subject,
        "template_key": template_key,
        "context": context or {},
        "recipients": recipients,
        "allow_unverified": allow_unverified,
        "queue": True,
    }
    if category_tag:
        payload["category_tag"] = category_tag
    if sender_id:
        payload["sender_id"] = sender_id
    return _relay_request(
        "POST",
        f"/api/campaigns/{external_key}/submit",
        payload=payload,
        session=session,
    )


def _readback_committed_receipt(
    *,
    idempotency_key: str,
    list_key: str,
    name: str,
    template_key: str,
    template_version: int | None,
    member_count: int,
    active_member_count: int,
    session: Any = None,
) -> dict[str, Any] | None:
    """Return a synthetic submit receipt once Relay's atomic batch commit is visible."""
    if active_member_count <= 0:
        return None
    try:
        batch = get_transient_batch(idempotency_key, session=session)
    except (RelayCampaignError, requests.RequestException):
        return None
    if not isinstance(batch, dict):
        return None
    raw_count = batch.get("message_count")
    message_count = int(raw_count) if isinstance(raw_count, int) else 0
    if message_count < active_member_count:
        return None
    template_keys = batch.get("template_keys")
    if isinstance(template_keys, list) and template_keys and template_key not in template_keys:
        return None
    status_counts = batch.get("status_counts")
    raw_skipped = status_counts.get("skipped", 0) if isinstance(status_counts, dict) else 0
    skipped_count = int(raw_skipped) if isinstance(raw_skipped, int) else 0
    versions = batch.get("template_versions")
    resolved_version: int | None = template_version
    if isinstance(versions, list) and versions and isinstance(versions[-1], int):
        resolved_version = versions[-1]
    return {
        "transient_recipient_list": {
            "key": list_key,
            "name": name,
            "member_count": member_count,
            "active_member_count": active_member_count,
        },
        "template_key": template_key,
        "template_version": resolved_version,
        "idempotency_key": idempotency_key,
        "created_count": message_count,
        "enqueued_count": max(message_count - skipped_count, 0),
        "skipped_count": skipped_count,
        "idempotent_replay_count": 0,
        "skipped": [],
    }


def _await_transient_batch_commit(
    *,
    idempotency_key: str,
    list_key: str,
    name: str,
    template_key: str,
    template_version: int | None,
    member_count: int,
    active_member_count: int,
    session: Any = None,
) -> dict[str, Any] | None:
    """Poll Relay's batch readback after an upstream gateway timeout cuts an in-flight POST."""
    if active_member_count <= 0:
        return None
    immediate = _readback_committed_receipt(
        idempotency_key=idempotency_key,
        list_key=list_key,
        name=name,
        template_key=template_key,
        template_version=template_version,
        member_count=member_count,
        active_member_count=active_member_count,
        session=session,
    )
    if immediate is not None:
        return immediate
    max_polls = max(1, int(TRANSIENT_READBACK_WAIT_SECONDS // TRANSIENT_READBACK_POLL_SECONDS))
    deadline = _monotonic() + TRANSIENT_READBACK_WAIT_SECONDS
    for _ in range(max_polls):
        if _monotonic() >= deadline:
            break
        _sleep_with_keepalive(TRANSIENT_READBACK_POLL_SECONDS)
        committed = _readback_committed_receipt(
            idempotency_key=idempotency_key,
            list_key=list_key,
            name=name,
            template_key=template_key,
            template_version=template_version,
            member_count=member_count,
            active_member_count=active_member_count,
            session=session,
        )
        if committed is not None:
            return committed
    return None


def submit_transient_list(
    *,
    list_key: str,
    name: str,
    template_key: str,
    idempotency_key: str,
    members: list[dict[str, Any]],
    context: dict[str, Any] | None = None,
    category: str = "",
    audience: str | None = None,
    template_version: int | None = None,
    session: Any = None,
) -> dict[str, Any]:
    """Submit a transient recipient list and all members in ONE request to Relay.

    ``template_version`` pins every message to exactly that published version.
    """
    payload: dict[str, Any] = {
        "audience": audience or get_cb_setting("RELAY_AUDIENCE") or DEFAULT_AUDIENCE,
        "client": get_cb_setting("RELAY_CLIENT"),
        "list": {"key": list_key, "name": name},
        "template_key": template_key,
        "idempotency_key": idempotency_key,
        "context": context or {},
        "members": members,
    }
    if category:
        payload["category_tag"] = category
    if template_version is not None:
        payload["template_version"] = template_version
    active_member_count = sum(1 for member in members if member.get("active", True) is not False)

    with _acquire_transient_submit_lock():
        for lock_attempt in range(TRANSIENT_LOCK_RETRY_ATTEMPTS + 1):
            _keep_worker_alive()
            try:
                return _relay_request(
                    "POST",
                    TRANSIENT_SEND_PATH,
                    payload=payload,
                    session=session,
                    timeout=TRANSIENT_SUBMIT_TIMEOUT_SECONDS,
                )
            except RelayTransientCampaignError as error:
                if error.ambiguous_in_flight and active_member_count > 0:
                    recovered = _await_transient_batch_commit(
                        idempotency_key=idempotency_key,
                        list_key=list_key,
                        name=name,
                        template_key=template_key,
                        template_version=template_version,
                        member_count=len(members),
                        active_member_count=active_member_count,
                        session=session,
                    )
                    if recovered is not None:
                        logger.info(
                            "Relay transient batch %s confirmed via readback after upstream "
                            "timeout (%d messages).",
                            idempotency_key,
                            recovered["created_count"],
                        )
                        return recovered
                elif (
                    error.code == "relay_lock_timeout"
                    and lock_attempt < TRANSIENT_LOCK_RETRY_ATTEMPTS
                ):
                    _sleep_with_keepalive(TRANSIENT_LOCK_RETRY_DELAY_SECONDS)
                    recovered = _readback_committed_receipt(
                        idempotency_key=idempotency_key,
                        list_key=list_key,
                        name=name,
                        template_key=template_key,
                        template_version=template_version,
                        member_count=len(members),
                        active_member_count=active_member_count,
                        session=session,
                    )
                    if recovered is not None:
                        return recovered
                    continue
                _record_post_failure(TRANSIENT_SEND_PATH, payload, error)
                raise
            except RelayCampaignError as error:
                _record_post_failure(TRANSIENT_SEND_PATH, payload, error)
                raise
    raise RelayCampaignError("Relay transient submission exhausted lock retries")


def get_transient_batch(idempotency_key: str, *, session: Any = None) -> dict[str, Any]:
    """Relay's aggregate counts for one transient batch (no recipient data)."""
    return _relay_request(
        "GET",
        f"/api/transient-recipient-lists/batches/{quote(idempotency_key, safe='')}",
        session=session,
    )


def cancel_transient_batch(idempotency_key: str, *, session: Any = None) -> dict[str, Any]:
    """Withdraw every message of one transient batch that Relay has not started sending."""
    return _relay_request(
        "POST",
        f"/api/transient-recipient-lists/batches/{quote(idempotency_key, safe='')}/cancel",
        payload={},
        session=session,
    )


def get_campaign_status(external_key: str, *, session: Any = None) -> dict[str, Any] | None:
    """Read campaign sent / delivered / pending counts from Relay."""
    base_url, api_key = _relay_config()
    if not base_url or not api_key or not external_key:
        return None
    try:
        data = _relay_request(
            "GET",
            f"/api/campaigns/{external_key}",
            session=session,
            timeout=10.0,
        )
    except (RelayCampaignError, requests.RequestException):
        return None
    campaign = (data or {}).get("campaign")
    if not isinstance(campaign, dict):
        return None
    recipient_count = int(campaign.get("recipient_count") or 0)
    sent_count = int(campaign.get("sent_count") or 0)
    skipped_count = int(campaign.get("skipped_count") or 0)
    delivered_count = int(campaign.get("delivered_count") or 0)
    pending_count = campaign.get("pending_count")
    if pending_count is None:
        pending_count = max(recipient_count - sent_count - skipped_count, 0)
    return {
        "external_key": external_key,
        "status": campaign.get("status") or "",
        "recipient_count": recipient_count,
        "sent_count": sent_count,
        "delivered_count": delivered_count,
        "pending_count": int(pending_count),
        "skipped_count": skipped_count,
    }
