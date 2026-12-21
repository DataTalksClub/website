"""Diagnostics for Relay durable-job submission failures without secrets or PII.

Every Relay request that fails is also logged (``relay_request_failed``) and
kept as a ``core.RelayRequestFailure`` row with the HTTP status, Relay's error
code and the refused field names, so a dead delivery can be explained without
replaying it (``record_request_failure``).
"""

from __future__ import annotations

import logging
import re
from copy import copy
from typing import Any

from community_base.kernel.redaction import REDACTED, mask_sensitive_spans, redact

_EMAIL_RE = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
_TAG_RE = re.compile(r"<[^>]{0,200}>")
_SPACE_RE = re.compile(r"\s+")
_INSTALLED = False
DETAIL_LIMIT = 300
EDGE_BLOCK_STATUS = 403
BODY_EXCERPT_LIMIT = 160
logger = logging.getLogger(__name__)


class _RecordingTransport:
    """Pass a request through and remember the response of the last one."""

    def __init__(self, transport: Any):
        self._transport = transport
        self.response: Any = None

    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        self.response = self._transport.request(method, url, **kwargs)
        return self.response


def _body_excerpt(response: Any) -> str:
    """A short, tag-free, address-free start of a non-JSON answer (an edge page)."""

    text = getattr(response, "text", None)
    if not isinstance(text, str) or not text:
        return ""
    flat = _SPACE_RE.sub(" ", _TAG_RE.sub(" ", text[:2000])).strip()
    masked = mask_sensitive_spans(flat)
    return _EMAIL_RE.sub(str(REDACTED), masked)[:BODY_EXCERPT_LIMIT]


def failure_detail(fields: Any, response: Any, has_document: bool) -> str:
    """``context.slack_url=required`` for a refused field, else the edge body start."""

    if isinstance(fields, dict) and fields:
        parts = [f"{name}={value}" for name, value in sorted(fields.items())]
        return "; ".join(parts)[:DETAIL_LIMIT]
    if has_document:
        # A JSON answer can echo the recipient (Relay's suppression answer
        # does): only its error code and fields are ever kept.
        return ""
    excerpt = _body_excerpt(response)
    edge = ""
    headers = getattr(response, "headers", None)
    if headers is not None:
        try:
            edge = str(headers.get("x-cache") or "")[:60]
        except Exception:
            edge = ""
    if edge and _SAFE_HEADER_RE.fullmatch(edge):
        excerpt = f"[{edge}] {excerpt}".strip()
    return excerpt[:DETAIL_LIMIT]


_SAFE_HEADER_RE = re.compile(r"[A-Za-z0-9 ._()-]+")
_SAFE_KEY_RE = re.compile(r"[A-Za-z0-9._:-]{1,200}")
_SAFE_CODE_RE = re.compile(r"[a-z][a-z0-9_.:-]{0,127}")


def record_request_failure(
    *,
    method: str,
    path: str,
    payload: Any,
    exc: BaseException,
    response: Any,
    relay_code: Any,
    fields: Any,
    has_document: bool,
) -> None:
    """Log one failed Relay request and keep it as a row.  Never raises.

    The row is written in its own savepoint so a failed insert cannot poison
    the caller's transaction; when the caller's transaction later rolls back
    the row goes with it and the log line remains.
    """

    try:
        status = getattr(response, "status_code", None)
        if not isinstance(status, int) or isinstance(status, bool) or not 100 <= status <= 599:
            status = getattr(exc, "status", None)
        if not isinstance(status, int) or isinstance(status, bool) or not 100 <= status <= 599:
            status = None
        code = getattr(exc, "code", None)
        error_code = code if isinstance(code, str) and _SAFE_CODE_RE.fullmatch(code) else ""
        relay = (
            relay_code
            if isinstance(relay_code, str) and _SAFE_CODE_RE.fullmatch(relay_code)
            else ""
        )
        key = payload.get("idempotency_key") if isinstance(payload, dict) else None
        key = key if isinstance(key, str) and _SAFE_KEY_RE.fullmatch(key) else ""
        detail = failure_detail(fields, response, has_document)
        logger.warning(
            "relay_request_failed",
            extra={
                "relay_method": str(method)[:8],
                "relay_path": str(path)[:200],
                "http_status": status,
                "reason": error_code or "unexpected",
                "relay_error_code": relay,
                "relay_detail": detail,
            },
        )
        from django.db import transaction

        from core.models import RelayRequestFailure

        with transaction.atomic():
            RelayRequestFailure.objects.create(
                method=str(method)[:8],
                path=str(path)[:200],
                status=status,
                error_code=error_code[:64],
                relay_code=relay,
                detail=detail,
                idempotency_key=key,
            )
    except Exception:
        pass


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        redacted = redact(value)
        if not isinstance(redacted, str):
            return str(REDACTED)
        if _EMAIL_RE.search(redacted):
            return _EMAIL_RE.sub(str(REDACTED), redacted)
        return redacted[:120]
    if isinstance(value, dict):
        return {str(k)[:64]: _sanitize_value(v) for k, v in list(value.items())[:20]}
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item) for item in list(value)[:10]]
    return type(value).__name__


def _extract_relay_error_details(document: Any) -> tuple[str | None, dict[str, Any] | None]:
    if not isinstance(document, dict):
        return None, None
    error_obj = document.get("error")
    if not isinstance(error_obj, dict):
        return None, None
    raw_code = error_obj.get("code")
    relay_code = _sanitize_value(raw_code) if isinstance(raw_code, str) and raw_code else None
    raw_fields = error_obj.get("fields")
    fields = _sanitize_value(raw_fields) if isinstance(raw_fields, dict) and raw_fields else None
    return relay_code, fields


def _error_code_for_persistence(exc: BaseException) -> str:
    """A safe JobIntent.last_error code for a submit failure (no PII)."""

    import re as _re

    candidate = getattr(exc, "relay_error_code", None) or getattr(exc, "code", None)
    if isinstance(candidate, str) and _re.fullmatch(r"[a-z][a-z0-9_.:-]{0,127}", candidate):
        # Keep only the Relay/durable codes the transactional health check
        # watches; anything else becomes the generic submit-failed code so the
        # spike is still queryable without leaking provider text.
        if candidate in {
            "relay_http_error",
            "relay_mail_rejected",
            "relay_unavailable",
            "relay_transport_error",
            "relay_timeout",
            "validation_error",
            "origin_not_configured",
        }:
            return candidate
        return "durable_submit_failed"
    return "durable_submit_failed"


def _persist_submit_failure(intent_id: Any, exc: BaseException) -> None:
    """Best-effort: stamp the intent so durable_job_submit_failed spikes are queryable.

    The scheduler swallows submit errors and leaves a pending intent; without
    a marker the transactional health check could only see the log.  A
    last_error code makes the spike visible to the ops alerter.  Never raises.
    """

    try:
        from community_base.jobs.models import JobIntent
        from django.utils import timezone as _timezone

        JobIntent.objects.filter(pk=intent_id).update(
            last_error=_error_code_for_persistence(exc),
            updated_at=_timezone.now(),
        )
    except Exception:
        pass


def build_submit_failure_extra(intent_id: Any, exc: BaseException) -> dict[str, Any]:
    """Build safe structured log extra for durable_job_submit_failed."""
    extra: dict[str, Any] = {
        "job_intent_id": str(intent_id),
        "error_type": type(exc).__name__,
    }
    relay_code = getattr(exc, "relay_error_code", None) or getattr(exc, "code", None)
    if relay_code is not None:
        extra["relay_error_code"] = _sanitize_value(relay_code)
    http_status = getattr(exc, "status", None)
    if http_status is not None:
        extra["http_status"] = http_status
    validation_fields = getattr(exc, "validation_fields", None)
    if isinstance(validation_fields, dict) and validation_fields:
        extra["validation_fields"] = _sanitize_value(validation_fields)
    return extra


def install_relay_diagnostics() -> None:
    """Attach Relay error metadata extraction and structured submit-failure logging."""
    global _INSTALLED
    if _INSTALLED:
        return

    from community_base.jobs import dispatch as dispatch_module
    from community_base.jobs.backends import get_backend
    from community_base.jobs.backends import relay as relay_backend
    from community_base.kernel import relay as kernel_relay
    from community_base.mail import relay_contacts
    from django.db import close_old_connections

    orig_request = kernel_relay.RelayClientBase._request
    orig_contacts_request = relay_contacts.RelayContactsClient._request

    def _request_with_error_details(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        *,
        expected: set[int],
        params: dict[str, str] | None = None,
        error_response=None,
    ) -> dict:
        captured: dict[str, Any] = {}

        def _capturing_error_response(status: int | None, document: dict | None):
            relay_code, fields = _extract_relay_error_details(document)
            captured["relay_error_code"] = relay_code
            captured["validation_fields"] = fields
            captured["has_document"] = document is not None
            if error_response is not None:
                classified = error_response(status, document)
                if classified is not None:
                    return classified
            if status == EDGE_BLOCK_STATUS and document is None:
                # A bare 403 that is not Relay's own JSON answer is the edge
                # (CloudFront WAF rate limit) refusing a client: it lifts by
                # itself, so the delivery is retried, not marked dead.  A JSON
                # 403 stays a refusal by Relay.
                return self.error_class("relay_http_error", retryable=True, status=status)
            return None

        # A shallow copy carries the recorder for this one request and leaves
        # a client the caller may share untouched.
        recorder = _RecordingTransport(self.transport)
        requester = copy(self)
        requester.transport = recorder
        try:
            return orig_request(
                requester,
                method,
                path,
                payload,
                expected=expected,
                params=params,
                error_response=_capturing_error_response,
            )
        except Exception as exc:
            if captured.get("relay_error_code") and not getattr(exc, "relay_error_code", None):
                exc.relay_error_code = captured["relay_error_code"]  # type: ignore[attr-defined]
            if captured.get("validation_fields") and not getattr(exc, "validation_fields", None):
                exc.validation_fields = captured["validation_fields"]  # type: ignore[attr-defined]
            record_request_failure(
                method=method,
                path=path,
                payload=payload,
                exc=exc,
                response=recorder.response,
                relay_code=captured.get("relay_error_code"),
                fields=captured.get("validation_fields"),
                has_document=bool(captured.get("has_document")),
            )
            raise

    def _best_effort_submit_with_details(intent_id) -> bool:
        try:
            backend = get_backend()
            if getattr(backend, "SUPPORTS_ASYNC_SUBMIT", False) is True:
                return bool(backend.submit_async(intent_id))
            backend.submit(intent_id)
        except Exception as exc:
            dispatch_module.logger.warning(
                "durable_job_submit_failed",
                extra=build_submit_failure_extra(intent_id, exc),
            )
            _persist_submit_failure(intent_id, exc)
            return False
        return True

    def _run_async_submit_with_details(intent_id, semaphore) -> bool:
        try:
            close_old_connections()
            relay_backend.submit(intent_id)
            return True
        except Exception as exc:
            dispatch_module.logger.warning(
                "durable_job_submit_failed",
                extra=build_submit_failure_extra(intent_id, exc),
            )
            _persist_submit_failure(intent_id, exc)
            return False
        finally:
            try:
                close_old_connections()
            finally:
                semaphore.release()

    def _contacts_request_with_error_details(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        *,
        expected: set[int],
        params: dict[str, str] | None = None,
    ) -> dict:
        recorder = _RecordingTransport(self.transport)
        requester = copy(self)
        requester.transport = recorder
        try:
            return orig_contacts_request(
                requester,
                method,
                path,
                payload,
                expected=expected,
                params=params,
            )
        except Exception as exc:
            status = getattr(recorder.response, "status_code", None)
            document = (
                kernel_relay._json_object(recorder.response)
                if recorder.response is not None
                else None
            )
            relay_code, fields = _extract_relay_error_details(document)
            if (
                isinstance(exc, relay_contacts.RelayContactsError)
                and recorder.response is not None
                and document is None
                and not exc.retryable
                and not exc.ambiguous
            ):
                # A non-JSON response (CloudFront WAF 403 block, gateway HTML
                # page, or 200 challenge page) is not Relay's own refusal.
                exc = relay_contacts.RelayContactsError(
                    exc.code,
                    retryable=True,
                    status=exc.status if exc.status is not None else status,
                )
            if relay_code and not getattr(exc, "relay_error_code", None):
                exc.relay_error_code = relay_code  # type: ignore[attr-defined]
            if fields and not getattr(exc, "validation_fields", None):
                exc.validation_fields = fields  # type: ignore[attr-defined]
            record_request_failure(
                method=method,
                path=path,
                payload=payload,
                exc=exc,
                response=recorder.response,
                relay_code=relay_code,
                fields=fields,
                has_document=document is not None,
            )
            raise exc

    kernel_relay.RelayClientBase._request = _request_with_error_details  # type: ignore[method-assign]
    relay_contacts.RelayContactsClient._request = _contacts_request_with_error_details  # type: ignore[method-assign]
    dispatch_module._best_effort_submit = _best_effort_submit_with_details
    if hasattr(relay_backend, "_run_async_submit"):
        relay_backend._run_async_submit = _run_async_submit_with_details
    _INSTALLED = True
