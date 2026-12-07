"""Diagnostics for Relay durable-job submission failures without secrets or PII."""

from __future__ import annotations

import re
from typing import Any

from community_base.kernel.redaction import REDACTED, redact

_EMAIL_RE = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
_INSTALLED = False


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
    from django.db import close_old_connections

    orig_request = kernel_relay.RelayClientBase._request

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
            if error_response is not None:
                return error_response(status, document)
            return None

        try:
            return orig_request(
                self,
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

    kernel_relay.RelayClientBase._request = _request_with_error_details  # type: ignore[method-assign]
    dispatch_module._best_effort_submit = _best_effort_submit_with_details
    if hasattr(relay_backend, "_run_async_submit"):
        relay_backend._run_async_submit = _run_async_submit_with_details
    _INSTALLED = True
