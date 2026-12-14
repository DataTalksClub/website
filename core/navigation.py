"""Database-owned primary navigation shared by Studio, the admin API, and the public shell."""

from __future__ import annotations

import logging
import re
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from community_base.kernel.services import ServiceContext, validate_actor_ref
from django.conf import settings
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import Prefetch
from django.urls import NoReverseMatch, reverse

from core.audit import AuditWriteContext, record_audit_event
from core.capabilities import (
    AdapterMetadata,
    Capability,
    ConcurrencyPolicy,
    IdempotencyPolicy,
    ServiceKind,
)
from core.db_router import wait_for_replica_replay
from core.idempotency import (
    IdempotencyResult,
    JsonObject,
    JsonValue,
    execute_idempotent,
    hash_idempotency_key,
)
from core.models import (
    AuditEvent,
    RevisionConflict,
    SiteNavigationEntry,
    SiteNavigationMenu,
)
from core.ttl_cache import MonotonicTTLCache, SharedTTLCache

logger = logging.getLogger(__name__)

PRIMARY_MENU_KEY = "primary"
NAVIGATION_SOURCES = frozenset({"studio", "admin_api"})
NAVIGATION_READ_PERMISSION = "core.read_site_navigation"
NAVIGATION_WRITE_PERMISSION = "core.change_site_navigation"
NAVIGATION_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
NAVIGATION_LABEL_MAX = 80
NAVIGATION_MIN_ENTRIES = 1
NAVIGATION_MAX_ENTRIES = 12
NAVIGATION_FORM_SLOTS = 12

NAVIGATION_TARGETS: tuple[tuple[str, str], ...] = (
    ("home", "Home"),
    ("events", "Events"),
    ("course_list", "Courses"),
    ("academy:home", "Academy"),
    ("resources", "Resources"),
    ("articles", "Blog"),
    ("podcast", "Podcast"),
    ("wiki-home", "Wiki"),
    ("books", "Books"),
    ("docs-home", "Docs"),
    ("newsletter", "Newsletter"),
    ("faq-home", "FAQ"),
    ("sponsors", "Sponsors"),
    ("slack", "Slack"),
)
NAVIGATION_TARGET_ALLOWLIST = frozenset(target for target, _label in NAVIGATION_TARGETS)
NAVIGATION_TARGET_CURRENT_KEYS = {
    "events": "events",
    "course_list": "courses",
    "academy:home": "academy",
    "resources": "resources",
    "articles": "blog",
    "podcast": "podcast",
    "wiki-home": "wiki",
    "books": "books",
    "docs-home": "docs",
    "newsletter": "newsletter",
    "faq-home": "faq",
    "sponsors": "sponsors",
    "slack": "slack",
}
DEFAULT_PRIMARY_NAVIGATION: tuple[tuple[str, str, str, int, bool], ...] = (
    ("events", "Events", "events", 1, True),
    ("courses", "Courses", "course_list", 2, True),
    ("academy", "Academy", "academy:home", 3, True),
    ("blog", "Blog", "articles", 4, True),
    ("podcast", "Podcast", "podcast", 5, True),
    ("wiki", "Wiki", "wiki-home", 6, True),
    ("books", "Books", "books", 7, True),
    ("docs", "Docs", "docs-home", 8, True),
    ("newsletter", "Newsletter", "newsletter", 9, True),
    ("sponsors", "Sponsors", "sponsors", 10, True),
    ("slack", "Slack", "slack", 11, True),
    ("resources", "Resources", "resources", 12, True),
)
# Ten same-weight links gave a first-time visitor no idea what mattered, so the
# masthead groups the stored entries by what they are for.  Membership is keyed
# by the entry's current key (one per target), so a relabelled or reordered entry
# stays in its group.
NAVIGATION_GROUPS: tuple[tuple[str, str, frozenset[str]], ...] = (
    ("learn", "Learn", frozenset({"courses", "academy", "resources", "faq"})),
    ("community", "Community", frozenset({"events", "podcast", "slack"})),
    ("read", "Read", frozenset({"blog", "wiki", "books", "docs", "newsletter"})),
)
_GROUP_BY_CURRENT_KEY = {
    current_key: key for key, _label, members in NAVIGATION_GROUPS for current_key in members
}
MASTHEAD_EXCLUDED_CURRENT_KEYS = frozenset({"sponsors"})
#: Targets drawn only while their release flag is on (the page 404s otherwise).
_FLAGGED_TARGETS = {"resources": "DOWNLOADS_CATALOG_ENABLED"}
BASE_WRITE_REDACTED = (
    "authorization",
    "body",
    "cookie",
    "csrfmiddlewaretoken",
    "token",
)
_WRITE_REDACTED = (
    *BASE_WRITE_REDACTED[:4],
    "entries",
    "label",
    BASE_WRITE_REDACTED[4],
)


class InvalidSiteNavigation(ValueError):
    """A complete navigation command or stored row failed validation."""

    def __init__(self, message: str, *, fields: dict[str, str] | None = None) -> None:
        self.fields = fields or {}
        super().__init__(message)


class SiteNavigationRevisionConflict(RuntimeError):
    """The submitted whole-menu revision no longer matches the stored menu."""

    def __init__(self, *, expected: int, actual: int) -> None:
        self.expected = expected
        self.actual = actual
        super().__init__(f"navigation expected revision {expected}, found {actual}")


@dataclass(frozen=True, slots=True)
class NormalizedNavigationEntry:
    key: str
    label: str
    target: str
    position: int
    visible: bool

    def as_dict(self) -> JsonObject:
        return {
            "key": self.key,
            "label": self.label,
            "target": self.target,
            "position": self.position,
            "visible": self.visible,
        }

    def identity_dict(self) -> JsonObject:
        return {
            "key": self.key,
            "target": self.target,
            "position": self.position,
            "visible": self.visible,
        }


@dataclass(frozen=True, slots=True)
class SiteNavigationCommandResult:
    menu: JsonObject
    replayed: bool

    def as_dict(self) -> JsonObject:
        return {**self.menu, "replayed": self.replayed}


def default_navigation_entries() -> tuple[NormalizedNavigationEntry, ...]:
    return tuple(
        NormalizedNavigationEntry(
            key=key,
            label=label,
            target=target,
            position=position,
            visible=visible,
        )
        for key, label, target, position, visible in DEFAULT_PRIMARY_NAVIGATION
    )


def default_navigation_menu() -> JsonObject:
    return {
        "menu": PRIMARY_MENU_KEY,
        "source": "code_default",
        "revision": 0,
        "entries": [entry.as_dict() for entry in default_navigation_entries()],
    }


def resolve_navigation_target(target: str) -> str:
    try:
        return reverse(target)
    except NoReverseMatch:
        return ""


def _reject_control_and_markup(
    value: str,
    *,
    field: str,
    error_cls: type[Any] = InvalidSiteNavigation,
) -> str:
    if any(
        character in "\r\n\t"
        or unicodedata.category(character).startswith("C")
        or unicodedata.category(character) in {"Zl", "Zp"}
        for character in value
    ):
        raise error_cls(
            f"{field} must be one safe line",
            fields={field: f"Enter one plain-text {field}."},
        )
    if "<" in value or ">" in value:
        raise error_cls(
            f"{field} cannot contain markup",
            fields={field: f"Enter plain text without markup in {field}."},
        )
    return value


def _normalize_key(value: object, *, field: str) -> str:
    if not isinstance(value, str) or NAVIGATION_KEY_PATTERN.fullmatch(value) is None:
        raise InvalidSiteNavigation(
            "navigation key is invalid",
            fields={field: "Enter a lowercase key of letters, numbers, and underscores."},
        )
    return value


def _normalize_label(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        raise InvalidSiteNavigation(
            "navigation label is invalid",
            fields={field: "Enter a plain-text label."},
        )
    normalized = _reject_control_and_markup(value, field=field).strip()
    if not 1 <= len(normalized) <= NAVIGATION_LABEL_MAX:
        raise InvalidSiteNavigation(
            "navigation label length is invalid",
            fields={field: "Enter a label of 1 to 80 characters."},
        )
    return normalized


def _normalize_target(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        raise InvalidSiteNavigation(
            "navigation target is invalid",
            fields={field: "Choose a registered public route."},
        )
    # The code-owned allowlist is the only gate: a URL, path or unknown route name
    # can never match it, and namespaced names such as "academy:home" must pass.
    if value not in NAVIGATION_TARGET_ALLOWLIST:
        raise InvalidSiteNavigation(
            "navigation target is invalid",
            fields={field: "Choose a registered public route."},
        )
    return value


def _normalize_position(value: object, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidSiteNavigation(
            "navigation position is invalid",
            fields={field: "Enter a unique position from 1 to 12."},
        )
    if not 1 <= value <= NAVIGATION_MAX_ENTRIES:
        raise InvalidSiteNavigation(
            "navigation position is invalid",
            fields={field: "Enter a unique position from 1 to 12."},
        )
    return value


def _normalize_visible(value: object, *, field: str) -> bool:
    if not isinstance(value, bool):
        raise InvalidSiteNavigation(
            "navigation visibility is invalid",
            fields={field: "Visible must be true or false."},
        )
    return value


def _normalize_entries(value: object) -> tuple[NormalizedNavigationEntry, ...]:
    if not isinstance(value, list):
        raise InvalidSiteNavigation(
            "navigation entries are invalid",
            fields={"entries": "Submit between 1 and 12 navigation entries."},
        )
    if not NAVIGATION_MIN_ENTRIES <= len(value) <= NAVIGATION_MAX_ENTRIES:
        raise InvalidSiteNavigation(
            "navigation entries are invalid",
            fields={"entries": "Submit between 1 and 12 navigation entries."},
        )
    normalized: list[NormalizedNavigationEntry] = []
    seen_keys: set[str] = set()
    seen_positions: set[int] = set()
    allowed_fields = {"key", "label", "target", "position", "visible"}
    for index, item in enumerate(value):
        prefix = f"entries.{index}"
        if not isinstance(item, dict):
            raise InvalidSiteNavigation(
                "navigation entries are invalid",
                fields={prefix: "Each entry must be an object."},
            )
        extra = set(item) - allowed_fields
        missing = allowed_fields - set(item)
        if extra or missing:
            raise InvalidSiteNavigation(
                "navigation entries are invalid",
                fields={
                    prefix: (
                        "Each entry must contain only key, label, target, position, and visible."
                    )
                },
            )
        entry = NormalizedNavigationEntry(
            key=_normalize_key(item.get("key"), field=f"{prefix}.key"),
            label=_normalize_label(item.get("label"), field=f"{prefix}.label"),
            target=_normalize_target(item.get("target"), field=f"{prefix}.target"),
            position=_normalize_position(item.get("position"), field=f"{prefix}.position"),
            visible=_normalize_visible(item.get("visible"), field=f"{prefix}.visible"),
        )
        if entry.key in seen_keys:
            raise InvalidSiteNavigation(
                "navigation keys must be unique",
                fields={f"{prefix}.key": "Each entry key must be unique."},
            )
        if entry.position in seen_positions:
            raise InvalidSiteNavigation(
                "navigation positions must be unique",
                fields={f"{prefix}.position": "Each entry position must be unique."},
            )
        seen_keys.add(entry.key)
        seen_positions.add(entry.position)
        normalized.append(entry)
    return tuple(sorted(normalized, key=lambda item: (item.position, item.key)))


def _normalize_expected_revision(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise InvalidSiteNavigation(
            "expected revision is invalid",
            fields={"expected_revision": "Enter the current menu revision."},
        )
    return value


def _require_source(
    source: object,
    *,
    allowed: frozenset[str] = NAVIGATION_SOURCES,
    noun: str = "navigation",
    error_cls: type[ValueError] = InvalidSiteNavigation,
) -> str:
    if source not in allowed:
        raise error_cls(f"{noun} source is invalid")
    return str(source)


def _require_actor_ref(
    actor_ref: object,
    context: ServiceContext | None,
    *,
    noun: str = "navigation",
    error_cls: type[ValueError] = InvalidSiteNavigation,
) -> str:
    if not isinstance(actor_ref, str) or not actor_ref:
        raise error_cls(f"{noun} actor is invalid")
    try:
        validate_actor_ref(actor_ref)
    except ValueError as error:
        raise error_cls(f"{noun} actor is invalid") from error
    if context is not None and context.actor_ref != actor_ref:
        raise error_cls(f"{noun} actor context is invalid")
    return actor_ref


def _idempotency_scope(
    actor_ref: str,
    *,
    capability_key: str = "site.navigation.write",
    noun: str = "navigation",
    error_cls: type[ValueError] = InvalidSiteNavigation,
) -> str:
    scope = f"{capability_key}:{actor_ref}"
    if len(scope) > 128:
        raise error_cls(f"{noun} actor scope is invalid")
    return scope


def serialize_navigation_menu(
    menu: SiteNavigationMenu,
    *,
    entries: tuple[NormalizedNavigationEntry, ...] | None = None,
) -> JsonObject:
    resolved = entries
    if resolved is None:
        resolved = tuple(
            NormalizedNavigationEntry(
                key=item.key,
                label=item.label,
                target=item.target,
                position=item.position,
                visible=item.visible,
            )
            for item in sorted(menu.entries.all(), key=lambda item: (item.position, item.key))
        )
    return {
        "menu": menu.key,
        "source": menu.source,
        "revision": menu.revision,
        "entries": [item.as_dict() for item in resolved],
    }


def _validate_stored_menu(payload: JsonObject) -> JsonObject:
    entries = _normalize_entries(payload.get("entries"))
    source = payload.get("source")
    if source not in NAVIGATION_SOURCES:
        raise InvalidSiteNavigation("stored navigation source is invalid")
    revision = payload.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise InvalidSiteNavigation("stored navigation revision is invalid")
    menu_key = payload.get("menu")
    if menu_key != PRIMARY_MENU_KEY:
        raise InvalidSiteNavigation("stored navigation menu is invalid")
    return {
        "menu": PRIMARY_MENU_KEY,
        "source": source,
        "revision": revision,
        "entries": [item.as_dict() for item in entries],
    }


def _load_menu(*, using: str) -> SiteNavigationMenu | None:
    return (
        SiteNavigationMenu.objects.using(using)
        .filter(key=PRIMARY_MENU_KEY)
        .prefetch_related(
            Prefetch(
                "entries",
                queryset=SiteNavigationEntry.objects.using(using).order_by("position", "key"),
            )
        )
        .first()
    )


def query_site_navigation(
    _query: object = None,
    *,
    context: ServiceContext | None = None,
    using: str = "default",
) -> JsonObject:
    """Resolve the primary menu with one bounded database lookup."""

    del context
    menu = _load_menu(using=using)
    if menu is None:
        return default_navigation_menu()
    return _validate_stored_menu(serialize_navigation_menu(menu))


_NAVIGATION_LABELS = frozenset({"core.sitenavigationmenu", "core.sitenavigationentry"})

#: The masthead is read on every HTML render.  As with the site announcement
#: (``core.site_settings``), the 5 s process-local entry mostly expired between
#: one worker's requests and refilled from the primary; the shared tier (local
#: Redis) serves every worker the same public entries, and a menu write
#: replaces its generation at once and again on commit (intake fd400b73).
_NAVIGATION_SHARED_CACHE: SharedTTLCache[str, tuple[JsonObject, ...]] = SharedTTLCache(
    "site-primary-navigation",
    ttl_seconds=3600,
    invalidated_by_labels=_NAVIGATION_LABELS,
)
_NAVIGATION_CACHE: MonotonicTTLCache[str, tuple[JsonObject, ...]] = MonotonicTTLCache(
    invalidated_by_labels=_NAVIGATION_LABELS,
)


def reset_public_navigation_cache() -> None:
    """Drop the public navigation cache, the process-local and the shared tier.

    As with the site announcement, a committed write resets it again once the
    standby has replayed it, since page renders may refill it from there.
    """

    _NAVIGATION_CACHE.clear()
    _NAVIGATION_SHARED_CACHE.clear()
    if wait_for_replica_replay():
        _NAVIGATION_CACHE.clear()
        _NAVIGATION_SHARED_CACHE.clear()
        from core.page_cache import _enabled, invalidate_anonymous_page_cache

        if _enabled():
            invalidate_anonymous_page_cache(reason="core.sitenavigationmenu.replica_replay")


def _load_public_primary_navigation(*, using: str) -> tuple[JsonObject, ...]:
    resolved = query_site_navigation(using=using)
    entries = resolved.get("entries")
    if not isinstance(entries, list):
        raise InvalidSiteNavigation("navigation query result is invalid")
    return _public_entries(entries)


def navigation_shared_read(
    *, using: str = "default", use_local: bool = True
) -> tuple[SharedTTLCache, str] | None:
    """The shared entry ``public_primary_navigation`` reads now, or ``None`` when held here."""

    return (
        None if use_local and _NAVIGATION_CACHE.holds(using) else (_NAVIGATION_SHARED_CACHE, using)
    )


def public_primary_navigation(
    *,
    using: str = "default",
    read_using: str | Callable[[], str] | None = None,
    use_local: bool = True,
) -> tuple[JsonObject, ...]:
    """Return visible public masthead entries, or fail closed to the code-owned default.

    ``using`` keys the cache; a miss loads from ``read_using`` (default: the
    same alias), as in ``core.site_settings.public_announcement``.
    """

    def from_database():
        alias = read_using() if callable(read_using) else read_using or using
        return _load_public_primary_navigation(using=alias)

    def load():
        return _NAVIGATION_SHARED_CACHE.get_or_compute(using, from_database)

    try:
        public_entries = _NAVIGATION_CACHE.get_or_compute(using, load) if use_local else load()
    except (DatabaseError, InvalidSiteNavigation) as error:
        logger.warning(
            "Public site navigation is unavailable (%s).",
            type(error).__name__,
        )
        public_entries = _public_entries(default_navigation_menu()["entries"])
    return public_entries


def _public_entries(entries: object) -> tuple[JsonObject, ...]:
    resolved: list[JsonObject] = []
    if not isinstance(entries, list):
        return ()
    for item in entries:
        if not isinstance(item, dict) or item.get("visible") is not True:
            continue
        target = item.get("target")
        label = item.get("label")
        key = item.get("key")
        if not isinstance(target, str) or not isinstance(label, str) or not isinstance(key, str):
            continue
        if target in _FLAGGED_TARGETS and not getattr(settings, _FLAGGED_TARGETS[target], False):
            continue
        href = resolve_navigation_target(target)
        if not href:
            continue
        resolved.append(
            {
                "key": key,
                "label": label,
                "href": href,
                "current_key": NAVIGATION_TARGET_CURRENT_KEYS.get(target, ""),
            }
        )
    return tuple(resolved)


def group_primary_navigation(
    entries: tuple[JsonObject, ...],
    current_key: str = "",
) -> tuple[tuple[JsonObject, ...], tuple[JsonObject, ...]]:
    """Split resolved public entries into the masthead's groups and its loose links.

    The menu itself stays database-owned; only its presentation is grouped here.
    Each group keeps the stored order of its entries, and a group with no visible
    entry is dropped.  Sponsors lives in the footer, so the masthead leaves it
    out.  An entry no group claims (Home, say) stays a plain link after the groups.
    A group is current when the page's ``current_key`` belongs to one of its entries.
    """

    by_current_key: dict[str, list[JsonObject]] = {}
    loose: list[JsonObject] = []
    for item in entries:
        item_key = item.get("current_key")
        if item_key in MASTHEAD_EXCLUDED_CURRENT_KEYS:
            continue
        if isinstance(item_key, str) and item_key in _GROUP_BY_CURRENT_KEY:
            by_current_key.setdefault(_GROUP_BY_CURRENT_KEY[item_key], []).append(item)
        else:
            loose.append(item)
    groups: list[JsonObject] = []
    for key, label, _members in NAVIGATION_GROUPS:
        items = by_current_key.get(key)
        if not items:
            continue
        groups.append(
            {
                "key": key,
                "label": label,
                "items": items,
                "current": bool(current_key)
                and any(item.get("current_key") == current_key for item in items),
            }
        )
    return tuple(groups), tuple(loose)


def _same_entries(
    current: tuple[NormalizedNavigationEntry, ...],
    proposed: tuple[NormalizedNavigationEntry, ...],
) -> bool:
    return tuple(item.as_dict() for item in current) == tuple(item.as_dict() for item in proposed)


def _assert_surviving_targets(
    current: tuple[NormalizedNavigationEntry, ...],
    proposed: tuple[NormalizedNavigationEntry, ...],
) -> None:
    current_by_key = {item.key: item for item in current}
    for index, item in enumerate(proposed):
        existing = current_by_key.get(item.key)
        if existing is None:
            continue
        if resolve_navigation_target(existing.target) != resolve_navigation_target(item.target):
            raise InvalidSiteNavigation(
                "navigation target cannot change for a surviving entry",
                fields={
                    f"entries.{index}.target": (
                        "Replace this entry instead of changing where its key points."
                    )
                },
            )


def _stored_entries(menu: SiteNavigationMenu) -> tuple[NormalizedNavigationEntry, ...]:
    return tuple(
        NormalizedNavigationEntry(
            key=item.key,
            label=item.label,
            target=item.target,
            position=item.position,
            visible=item.visible,
        )
        for item in sorted(menu.entries.all(), key=lambda item: (item.position, item.key))
    )


def _replace_entries(
    menu: SiteNavigationMenu,
    entries: tuple[NormalizedNavigationEntry, ...],
    *,
    using: str,
) -> None:
    SiteNavigationEntry.objects.using(using).filter(menu=menu).delete()
    for entry in entries:
        SiteNavigationEntry.objects.using(using).create(
            menu=menu,
            key=entry.key,
            label=entry.label,
            target=entry.target,
            position=entry.position,
            visible=entry.visible,
        )


def _apply_navigation(
    entries: tuple[NormalizedNavigationEntry, ...],
    *,
    expected_revision: int,
    source: str,
    context: AuditWriteContext,
    using: str,
) -> JsonObject:
    menu = _load_menu(using=using)
    actual_revision = menu.revision if menu is not None else 0
    if expected_revision != actual_revision:
        raise SiteNavigationRevisionConflict(
            expected=expected_revision,
            actual=actual_revision,
        )
    current = () if menu is None else _stored_entries(menu)
    comparable = default_navigation_entries() if menu is None else current
    _assert_surviving_targets(current, entries)
    if _same_entries(comparable, entries):
        payload = default_navigation_menu() if menu is None else serialize_navigation_menu(menu)
        return {
            "source": payload["source"],
            "revision": payload["revision"],
            "changed": False,
            "entries": [item.identity_dict() for item in entries],
        }

    before_revision = actual_revision
    if menu is None:
        try:
            menu = SiteNavigationMenu.objects.using(using).create(
                key=PRIMARY_MENU_KEY,
                source=source,
                revision=1,
            )
        except IntegrityError as error:
            current_menu = SiteNavigationMenu.objects.using(using).get(key=PRIMARY_MENU_KEY)
            raise SiteNavigationRevisionConflict(
                expected=0,
                actual=current_menu.revision,
            ) from error
    else:
        menu.source = source
        menu.revision += 1
        try:
            menu.save(using=using, update_fields=("source", "revision", "updated_at"))
        except RevisionConflict as error:
            raise SiteNavigationRevisionConflict(
                expected=error.expected,
                actual=error.actual,
            ) from error
    try:
        _replace_entries(menu, entries, using=using)
    except IntegrityError as error:
        raise InvalidSiteNavigation(
            "navigation entries conflict",
            fields={"entries": "Each entry key and position must be unique."},
        ) from error
    menu = _load_menu(using=using)
    if menu is None:
        raise InvalidSiteNavigation("navigation menu is unavailable")
    current_by_key = {item.key: item for item in current}
    changed_keys = sorted(set(current_by_key) ^ {item.key for item in entries})
    updated_keys = sorted(
        item.key
        for item in entries
        if item.key in current_by_key and item.as_dict() != current_by_key[item.key].as_dict()
    )
    record_audit_event(
        action="core.site_navigation.updated",
        target_type="core.site_navigation",
        target_id=menu.id,
        target_label=PRIMARY_MENU_KEY,
        outcome=AuditEvent.Outcome.SUCCEEDED,
        context=context,
        changes={
            "revision": {"before": before_revision, "after": menu.revision},
        },
        metadata={
            "source": source,
            "changed_keys": changed_keys + updated_keys,
        },
        using=using,
    )
    reset_public_navigation_cache()
    transaction.on_commit(reset_public_navigation_cache, using=using)
    return {
        "source": menu.source,
        "revision": menu.revision,
        "changed": True,
        "entries": [item.identity_dict() for item in entries],
    }


def replace_site_navigation(
    *,
    entries: object,
    expected_revision: object,
    source: str,
    idempotency_key: str,
    actor_ref: str,
    actor_id: Any | None = None,
    api_principal_id: uuid.UUID | None = None,
    context: ServiceContext | None = None,
    using: str = "default",
) -> SiteNavigationCommandResult:
    """Normalize and atomically replace the primary menu."""

    source_value = _require_source(source)
    actor = _require_actor_ref(actor_ref, context)
    normalized = _normalize_entries(entries)
    revision = _normalize_expected_revision(expected_revision)
    scope = _idempotency_scope(actor)
    service_context = context or ServiceContext.from_current(actor_ref=actor)
    audit_context = AuditWriteContext.from_service_context(
        service_context,
        actor_id=actor_id,
        api_principal_id=api_principal_id,
        idempotency_key_hash=hash_idempotency_key(scope, idempotency_key),
    )
    request: JsonObject = {
        "entries": [item.as_dict() for item in normalized],
        "expected_revision": revision,
    }
    result: IdempotencyResult = execute_idempotent(
        scope=scope,
        key=idempotency_key,
        request=request,
        command=lambda: _apply_navigation(
            normalized,
            expected_revision=revision,
            source=source_value,
            context=audit_context,
            using=using,
        ),
        using=using,
    )
    payload = result.value
    source_result = payload.get("source")
    revision_result = payload.get("revision")
    changed_result = payload.get("changed")
    stored_entries = payload.get("entries")
    if (
        source_result not in NAVIGATION_SOURCES | {"code_default"}
        or not isinstance(source_result, str)
        or isinstance(revision_result, bool)
        or not isinstance(revision_result, int)
        or revision_result < 0
        or not isinstance(changed_result, bool)
        or not isinstance(stored_entries, list)
        or len(stored_entries) != len(normalized)
    ):
        raise InvalidSiteNavigation("navigation replay result is invalid")
    reconstructed: list[JsonValue] = [item.as_dict() for item in normalized]
    return SiteNavigationCommandResult(
        menu={
            "menu": PRIMARY_MENU_KEY,
            "source": source_result,
            "revision": revision_result,
            "entries": reconstructed,
            "changed": changed_result,
        },
        replayed=result.replayed,
    )


def _navigation_factory() -> JsonObject:
    return default_navigation_menu()


def _navigation_field_policy(_actor: object, field: str) -> bool:
    return field == "entries"


SITE_NAVIGATION_READ = Capability(
    key="site.navigation.read",
    description="Read the public site primary navigation",
    service_kind=ServiceKind.QUERY,
    service=query_site_navigation,
    django_permission=NAVIGATION_READ_PERMISSION,
    studio=AdapterMetadata(
        route="studio:navigation",
        method="GET",
        operation_id="site.navigation.read.html",
    ),
    admin_api=AdapterMetadata(
        route="/api/v1/admin/navigation",
        method="GET",
        operation_id="site.navigation.read",
        scopes=("site.navigation.read",),
        result_schema="SiteNavigation",
        rate_class="read",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.NONE,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="core.site_navigation.read",
    redacted_fields=("authorization", "cookie", "label", "token"),
    test_factory=_navigation_factory,
)

SITE_NAVIGATION_WRITE = Capability(
    key="site.navigation.write",
    description="Replace the public site primary navigation",
    service_kind=ServiceKind.COMMAND,
    service=replace_site_navigation,
    django_permission=NAVIGATION_WRITE_PERMISSION,
    studio=AdapterMetadata(
        route="studio:navigation",
        method="POST",
        operation_id="site.navigation.write.html",
        writable_fields=("entries",),
    ),
    admin_api=AdapterMetadata(
        route="/api/v1/admin/navigation",
        method="PUT",
        operation_id="site.navigation.write",
        scopes=("site.navigation.write",),
        request_schema="SiteNavigationReplaceRequest",
        result_schema="SiteNavigationCommandResult",
        writable_fields=("entries",),
        rate_class="write",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.REQUIRED,
    concurrency=ConcurrencyPolicy.IF_MATCH,
    audit_action="core.site_navigation.updated",
    redacted_fields=_WRITE_REDACTED,
    test_factory=_navigation_factory,
    field_policy=_navigation_field_policy,
)

SITE_NAVIGATION_CAPABILITIES = (SITE_NAVIGATION_READ, SITE_NAVIGATION_WRITE)
