import logging
from dataclasses import dataclass, field
from typing import Any, Protocol

from community_base.kernel.redaction import REDACTED, is_sensitive_field, redact
from django.conf import settings

from core.runtime_config import get_str_setting
from core.safe_logging import safe_traceback
from core.ttl_cache import MonotonicTTLCache

logger = logging.getLogger(__name__)

JSON_FORMATTER_PROPERTY_KEYS = {"timestamp", "level", "logger", "message"}
LOG_RECORD_PROPERTY_KEYS = (
    set(
        logging.LogRecord(
            name="observability",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="",
            args=(),
            exc_info=None,
        ).__dict__
    )
    | {"asctime", "message"}
    | JSON_FORMATTER_PROPERTY_KEYS
)

RESERVED_PROPERTY_KEYS = {
    "event",
    "environment",
    "version",
    "source_sha",
    "image_digest",
    "schema_version",
    "distinct_id",
} | LOG_RECORD_PROPERTY_KEYS


@dataclass(frozen=True)
class AppEvent:
    name: str
    distinct_id: str
    properties: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Keep every backend (including copied CloudWatch formatting) behind
        # one redaction boundary.  A caller may provide an email or provider
        # identifier as ``distinct_id``; it must never become a metric field.
        object.__setattr__(self, "distinct_id", str(redact(self.distinct_id)))

    def normalized_properties(self) -> dict[str, Any]:
        normalized = {
            "event": redact(self.name),
            "schema_version": redact(event_schema_version()),
            "environment": redact(observability_environment()),
            "version": redact(getattr(settings, "VERSION", "")),
            "source_sha": redact(getattr(settings, "SOURCE_SHA", None)),
            "image_digest": redact(getattr(settings, "IMAGE_DIGEST", None)),
        }
        for key, value in self.properties.items():
            safe_value = REDACTED if is_sensitive_field(key) else redact(value)
            if key in RESERVED_PROPERTY_KEYS:
                normalized[f"app_{key}"] = safe_value
                continue
            normalized[key] = safe_value
        return normalized


class EventBackend(Protocol):
    def record(self, event: AppEvent) -> None:
        pass


def observability_environment() -> str:
    return getattr(settings, "OBSERVABILITY_ENVIRONMENT", "local")


#: The schema version stamped on every event, resolved once per process per
#: five minutes and cleared by any settings write in this process.  Resolving
#: it through the router sent its stamp and value reads to the primary
#: whenever the request had already written -- two primary round trips on
#: every sign-in callback (intake f4482c77).
_schema_version_cache: MonotonicTTLCache[str, str] = MonotonicTTLCache(
    ttl_seconds=300.0,
    invalidated_by_labels=frozenset({"core.operationalsetting", "cb_config.setting"}),
)


def _settings_read_alias() -> str | None:
    """The local standby when one is configured: a tunable, not request state."""

    return "replica" if "replica" in settings.DATABASES else None


_SCHEMA_KEY = "observability.event_schema_version"


def schema_annotations() -> dict[str, Any]:
    """Only cold workers need the event setting alongside the member."""
    from core.runtime_config import stored_setting_annotation

    if _schema_version_cache.holds(_SCHEMA_KEY):
        return {}
    return {"_event_schema": stored_setting_annotation(_SCHEMA_KEY)}


def remember_event_schema(user: Any) -> None:
    if not hasattr(user, "_event_schema"):
        return
    row = user._event_schema
    del user._event_schema
    from core.request_cache import current_memo

    memo = current_memo()
    if memo is not None:
        memo[_SCHEMA_KEY] = row


def _load_schema_version() -> str:
    from core.request_cache import current_memo
    from core.runtime_config import resolve_prefetched_string

    memo = current_memo()
    if memo is not None and _SCHEMA_KEY in memo:
        return resolve_prefetched_string(_SCHEMA_KEY, memo.pop(_SCHEMA_KEY))
    return get_str_setting(_SCHEMA_KEY, using=_settings_read_alias())


def event_schema_version() -> str:
    return _schema_version_cache.get_or_compute(_SCHEMA_KEY, _load_schema_version)


def record_event(
    name: str,
    *,
    request=None,
    user=None,
    distinct_id: str | None = None,
    properties: dict[str, Any] | None = None,
) -> None:
    event = AppEvent(
        name=name,
        distinct_id=resolved_distinct_id(
            request=request,
            user=user,
            distinct_id=distinct_id,
        ),
        properties=event_properties(request=request, properties=properties),
    )
    for backend in configured_event_backends():
        try:
            backend.record(event)
        except Exception:
            logger.exception(
                "observability backend failed for event=%s",
                event.name,
            )


def report_exception(
    exc: BaseException,
    *,
    name: str = "exception",
    request=None,
    user=None,
    properties: dict[str, Any] | None = None,
) -> None:
    record_event(
        name,
        request=request,
        user=user,
        properties=properties,
    )
    # Exception values can contain credentials, email addresses, request
    # bodies, or provider responses. Keep the exception class and safe frame
    # locations while omitting values and source lines.
    logger.error(
        "observability exception reported type=%s",
        type(exc).__name__,
        extra={
            **safe_logging_extra(properties or {}),
            "exception_type": type(exc).__name__,
            "traceback": safe_traceback((type(exc), exc, exc.__traceback__)),
        },
    )


def resolved_distinct_id(
    *,
    request=None,
    user=None,
    distinct_id: str | None = None,
) -> str:
    if distinct_id:
        return distinct_id

    resolved_user = user
    if resolved_user is None and request is not None:
        resolved_user = getattr(request, "user", None)

    if getattr(resolved_user, "is_authenticated", False):
        return f"user:{resolved_user.pk}"

    return "anonymous"


def event_properties(
    *,
    request=None,
    properties: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result = dict(properties or {})
    if request is None:
        return result

    path = getattr(request, "path", "")
    method = getattr(request, "method", "")
    if path:
        result.setdefault("path", path)
    if method:
        result.setdefault("method", method)
    return result


def configured_event_backends() -> list[EventBackend]:
    backends = []
    backend_names = getattr(settings, "OBSERVABILITY_EVENT_BACKENDS", ["log"])
    for backend_name in backend_names:
        backend = event_backend(backend_name)
        if backend is not None:
            backends.append(backend)
    return backends


def event_backend(name: str) -> EventBackend | None:
    normalized_name = name.strip().lower()
    if normalized_name == "noop":
        return NoopEventBackend()
    if normalized_name == "log":
        return LogEventBackend()
    if normalized_name == "cloudwatch":
        from course_management.observability.cloudwatch import (
            CloudWatchMetricsEventBackend,
        )

        return CloudWatchMetricsEventBackend()

    logger.warning("Unknown observability event backend: %s", name)
    return None


class LogEventBackend:
    def record(self, event: AppEvent) -> None:
        extra = event.normalized_properties()
        extra["distinct_id"] = redact(event.distinct_id)
        logger.info("app_event", extra=extra)


class NoopEventBackend:
    def record(self, event: AppEvent) -> None:
        return


def safe_logging_extra(properties: dict[str, Any]) -> dict[str, Any]:
    safe = {}
    for key, value in properties.items():
        safe_value = REDACTED if is_sensitive_field(key) else redact(value)
        if key in LOG_RECORD_PROPERTY_KEYS:
            safe[f"app_{key}"] = safe_value
            continue
        safe[key] = safe_value
    return safe
