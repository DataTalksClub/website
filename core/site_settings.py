"""Public-safe site settings shared by public views, Studio, and the admin API."""

from __future__ import annotations

import unicodedata
import uuid
from collections.abc import Callable
from typing import Any

from community_base.kernel.services import ServiceContext

from core.capabilities import (
    AdapterMetadata,
    Capability,
    ConcurrencyPolicy,
    IdempotencyPolicy,
    ServiceKind,
)
from core.configuration import (
    InvalidOperationalSetting,
    OperationalSettingDefinition,
    register_operational_setting,
)
from core.db_router import wait_for_replica_replay
from core.idempotency import JsonObject, JsonValue
from core.models import OperationalSetting
from core.settings_batch import (
    InvalidSettingsBatch,
    SettingsBatchResult,
    SettingsRevisionConflict,
    SettingsScope,
    query_settings,
    scope_settings_factory,
    update_settings,
)
from core.ttl_cache import MonotonicTTLCache, SharedTTLCache

ANNOUNCEMENT_ENABLED_KEY = "site.announcement.enabled"
ANNOUNCEMENT_MESSAGE_KEY = "site.announcement.message"
SITE_ANNOUNCEMENT_GROUP = "site.announcement"
SITE_SETTINGS_DOCS_REFERENCE = "_docs/specs/01-platform-architecture.md"
SITE_SETTINGS_READ_PERMISSION = "core.read_operational_settings"
SITE_SETTINGS_WRITE_PERMISSION = "core.change_operational_settings"
SITE_SETTINGS_KEYS = (ANNOUNCEMENT_ENABLED_KEY, ANNOUNCEMENT_MESSAGE_KEY)
SITE_SETTINGS_AUDIT_READ = "core.operational_settings.read"
SITE_SETTINGS_AUDIT_WRITE = "core.operational_settings.batch_updated"

#: The two batch errors keep their announcement-era names because Studio and the
#: admin API import them; they are the shared errors from ``core.settings_batch``.
InvalidSiteSettingsBatch = InvalidSettingsBatch
SiteSettingsRevisionConflict = SettingsRevisionConflict
SiteSettingsBatchResult = SettingsBatchResult


def _normalize_announcement_message(value: JsonValue) -> JsonValue:
    if not isinstance(value, str):
        raise InvalidOperationalSetting("announcement message must be a string")
    if any(
        character in "\r\n\t"
        or unicodedata.category(character).startswith("C")
        or unicodedata.category(character) in {"Zl", "Zp"}
        for character in value
    ):
        raise InvalidOperationalSetting("announcement message must be one safe line")
    normalized = value.strip()
    if len(normalized) > 500:
        raise InvalidOperationalSetting("announcement message must not exceed 500 characters")
    if "<" in normalized or ">" in normalized:
        raise InvalidOperationalSetting("announcement message cannot contain markup")
    return normalized


ANNOUNCEMENT_ENABLED = register_operational_setting(
    OperationalSettingDefinition(
        key=ANNOUNCEMENT_ENABLED_KEY,
        group=SITE_ANNOUNCEMENT_GROUP,
        label="Show site announcement",
        description=(
            "Show the public site announcement only when it is enabled and its trimmed message "
            "is not empty."
        ),
        value_type=OperationalSetting.ValueType.BOOLEAN,
        default=False,
        validation={},
        docs_reference=SITE_SETTINGS_DOCS_REFERENCE,
        lifecycle="active",
        cache_policy="uncached",
        sensitivity="public",
    )
)

ANNOUNCEMENT_MESSAGE = register_operational_setting(
    OperationalSettingDefinition(
        key=ANNOUNCEMENT_MESSAGE_KEY,
        group=SITE_ANNOUNCEMENT_GROUP,
        label="Announcement message",
        description=(
            "Public plain text shown only when the site announcement is enabled and this "
            "trimmed message is not empty."
        ),
        value_type=OperationalSetting.ValueType.STRING,
        default="",
        validation={
            "max_length": 500,
            "single_line": True,
            "trim": True,
            "markup": False,
        },
        docs_reference=SITE_SETTINGS_DOCS_REFERENCE,
        lifecycle="active",
        cache_policy="uncached",
        sensitivity="public",
        validator=_normalize_announcement_message,
    )
)


SITE_SETTINGS_SCOPE = SettingsScope(
    keys=SITE_SETTINGS_KEYS,
    sensitivity="public",
    audit_label="site.announcement",
    audit_action_write=SITE_SETTINGS_AUDIT_WRITE,
    idempotency_prefix="site.settings.write",
)


def query_site_settings(
    _query: object = None,
    *,
    context: ServiceContext | None = None,
    using: str = "default",
) -> JsonObject:
    """Resolve all public site settings with one bounded database query."""

    del context
    return query_settings(SITE_SETTINGS_SCOPE, using=using)


def update_site_settings(
    *,
    updates: object,
    source: str,
    idempotency_key: str,
    actor_ref: str,
    actor_id: Any | None = None,
    api_principal_id: uuid.UUID | None = None,
    context: ServiceContext | None = None,
    using: str = "default",
) -> SettingsBatchResult:
    """Normalize and atomically apply one actor-scoped idempotent batch."""

    return update_settings(
        SITE_SETTINGS_SCOPE,
        updates=updates,
        source=source,
        idempotency_key=idempotency_key,
        actor_ref=actor_ref,
        actor_id=actor_id,
        api_principal_id=api_principal_id,
        context=context,
        using=using,
    )


_ANNOUNCEMENT_LABELS = frozenset({"core.operationalsetting", "cb_config.setting"})

#: Every HTML render reads the banner through ``core.context_processors``.  The
#: process-local entry lives 5 s, and at real traffic a Gunicorn worker sees
#: one request every few seconds, so most renders refilled it from the primary
#: (two settings queries over the WireGuard link, intake fd400b73).  The shared
#: tier (local Redis) holds the same public value for every worker; a settings
#: write replaces its generation at once and again on commit, so the banner
#: still changes within the 5 s process-local window.
_ANNOUNCEMENT_SHARED_CACHE: SharedTTLCache[str, JsonObject | None] = SharedTTLCache(
    "site-announcement",
    ttl_seconds=3600,
    invalidated_by_labels=_ANNOUNCEMENT_LABELS,
)
_ANNOUNCEMENT_CACHE: MonotonicTTLCache[str, JsonObject | None] = MonotonicTTLCache(
    invalidated_by_labels=_ANNOUNCEMENT_LABELS,
)


def reset_public_announcement_cache() -> None:
    """Drop the public announcement cache, the process-local and the shared tier.

    Page renders may load the banner from the standby (``read_using``), so
    after a committed write the reset runs again once the standby replays it:
    a render that refilled the entry from not-yet-replayed rows in between
    cannot keep the old banner for the shared TTL.
    """

    _ANNOUNCEMENT_CACHE.clear()
    _ANNOUNCEMENT_SHARED_CACHE.clear()
    if wait_for_replica_replay():
        _ANNOUNCEMENT_CACHE.clear()
        _ANNOUNCEMENT_SHARED_CACHE.clear()
        from core.page_cache import _enabled, invalidate_anonymous_page_cache

        if _enabled():
            invalidate_anonymous_page_cache(reason="core.operationalsetting.replica_replay")


def _load_public_announcement(*, using: str) -> JsonObject | None:
    settings = query_site_settings(using=using).get("settings")
    if not isinstance(settings, list):
        raise InvalidOperationalSetting("site setting query result is invalid")
    by_key: dict[str, JsonObject] = {}
    for item in settings:
        if not isinstance(item, dict):
            raise InvalidOperationalSetting("site setting query result is invalid")
        key = item.get("key")
        if not isinstance(key, str):
            raise InvalidOperationalSetting("site setting query result is invalid")
        by_key[key] = item
    if any(key not in by_key for key in SITE_SETTINGS_KEYS):
        raise InvalidOperationalSetting("site setting query result is incomplete")
    enabled = by_key[ANNOUNCEMENT_ENABLED_KEY]["value"]
    message = by_key[ANNOUNCEMENT_MESSAGE_KEY]["value"]
    if enabled is not True or not isinstance(message, str) or not message:
        return None
    return {"message": message}


def announcement_shared_read(
    *, using: str = "default", use_local: bool = True
) -> tuple[SharedTTLCache, str] | None:
    """The shared entry ``public_announcement`` would read now, or ``None`` when held locally.

    ``core.context_processors.site_context`` reads it together with the
    navigation's (``core.ttl_cache.prefetch_shared_entries``).
    """

    return (
        None
        if use_local and _ANNOUNCEMENT_CACHE.holds(using)
        else (_ANNOUNCEMENT_SHARED_CACHE, using)
    )


def public_announcement(
    *,
    using: str = "default",
    read_using: str | Callable[[], str] | None = None,
    use_local: bool = True,
) -> JsonObject | None:
    """Return the cached public banner model, or fail closed to no banner.

    ``using`` keys the cache; a miss loads from ``read_using`` (default: the
    same alias), so a safe page render can refill it from the standby while
    sharing one entry with every other caller.
    """

    def from_database():
        alias = read_using() if callable(read_using) else read_using or using
        return _load_public_announcement(using=alias)

    def load():
        return _ANNOUNCEMENT_SHARED_CACHE.get_or_compute(using, from_database)

    return _ANNOUNCEMENT_CACHE.get_or_compute(using, load) if use_local else load()


def _settings_factory() -> JsonObject:
    return scope_settings_factory(SITE_SETTINGS_SCOPE)


def _settings_field_policy(_actor: object, field: str) -> bool:
    return field == "updates"


SITE_SETTINGS_READ = Capability(
    key="site.settings.read",
    description="Read public-safe site settings",
    service_kind=ServiceKind.QUERY,
    service=query_site_settings,
    django_permission=SITE_SETTINGS_READ_PERMISSION,
    studio=AdapterMetadata(
        route="studio:settings",
        method="GET",
        operation_id="site.settings.read.html",
    ),
    admin_api=AdapterMetadata(
        route="/api/v1/admin/settings",
        method="GET",
        operation_id="site.settings.read",
        scopes=("site.settings.read",),
        result_schema="SiteSettings",
        rate_class="read",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.NONE,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action=SITE_SETTINGS_AUDIT_READ,
    redacted_fields=("authorization", "cookie", "default", "token", "value"),
    test_factory=_settings_factory,
)

SITE_SETTINGS_WRITE = Capability(
    key="site.settings.write",
    description="Update public-safe site settings",
    service_kind=ServiceKind.COMMAND,
    service=update_site_settings,
    django_permission=SITE_SETTINGS_WRITE_PERMISSION,
    studio=AdapterMetadata(
        route="studio:settings",
        method="POST",
        operation_id="site.settings.write.html",
        writable_fields=("updates",),
    ),
    admin_api=AdapterMetadata(
        route="/api/v1/admin/settings",
        method="POST",
        operation_id="site.settings.write",
        scopes=("site.settings.write",),
        request_schema="SiteSettingsBatchRequest",
        result_schema="SiteSettingsBatchResult",
        writable_fields=("updates",),
        rate_class="write",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.REQUIRED,
    concurrency=ConcurrencyPolicy.REVISION,
    audit_action=SITE_SETTINGS_AUDIT_WRITE,
    redacted_fields=(
        "authorization",
        "body",
        "cookie",
        "csrfmiddlewaretoken",
        "default",
        "token",
        "updates",
        "value",
    ),
    test_factory=_settings_factory,
    field_policy=_settings_field_policy,
)

SITE_SETTING_CAPABILITIES = (SITE_SETTINGS_READ, SITE_SETTINGS_WRITE)
