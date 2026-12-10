"""Cross-request cache for the public parts of signed-in pages.

Signed-in requests bypass ``core.page_cache`` by construction: their pages
carry the viewer's name, enrollment and registration state, staff controls
and CSRF tokens, so a whole rendered page can never be shared.  Most of the
work behind those pages is public, though -- the course catalogue, the event
record, the lesson body -- and before this module every signed-in request
recomputed it from the database.

``shared_public_value`` keeps such a public value in the same shared backend
as the anonymous pages (``CACHES["anonymous_pages"]``) under the same
freshness rules:

* the key carries the page-cache invalidation generation of the families the
  value reads (intake 78b03d11): the global generation plus ``families=``, or
  the families its builder's module is reviewed to read
  (``BUILDER_MODULE_FAMILIES``), or every family when neither says.  A
  content write orphans the values that read its family exactly as it
  orphans the anonymous pages, and leaves the others alone;
* the key also carries the value's shape (intake 949f18e6), not the release:
  ``SHARED_PUBLIC_CACHE_VERSION``, the migration state of every installed app
  (a pickled model instance only loads into the fields it was pickled with)
  and a digest of the source file defining the builder (a change to the code
  that builds -- and therefore shapes -- the value).  A release that changes
  none of them keeps every entry; ~6 releases an hour used to empty them all;
* an optional ``bucket`` (for example today's date) keeps a value that is
  derived from the clock from outliving the period it was computed for;
* every entry also carries a TTL, which is the backstop for values that move
  with count-only writes (registrations), which never bump the generation.

Isolation is the caller's contract and is enforced by the signature: the
builder takes no arguments, so it cannot see the request, the user or the
CSRF token, and callers pass only public identifiers (an event id, a lesson
id) as key parts.  Values must be plain picklable data or public model
instances; anything derived from the viewer is applied per request on top of
the cached value.

Round trips (intake 949f18e6): a course, cohort or lesson page reads 9-11
shared values, and each used to be its own ``GET``.  Every ``GET``/``HEAD``
page now remembers the keys it read in a small per-page list (the prefetch
manifest, keyed by the path and stamped with the generation), and the first
shared read of the next request fetches that list together with the
generation tokens and then every key on it with one ``get_many``: two round
trips for a warm signed-in page, however many values it reads.  A key the list does not name yet is
read on its own and added to the list.  A value addressed by the query string
(one gallery page of many under one path) passes ``prefetch=False``: it is read
on its own and never listed, or every ``?page=N`` would fetch the other pages'
values (intake d981bebb: 5 MB per gallery request).

Every backend failure -- a value that no longer unpickles included -- fails
open to calling the builder directly.
"""

from __future__ import annotations

import functools
import hashlib
import logging
import os
from collections.abc import Callable, Iterable
from typing import Any

from django.conf import settings

from core.page_cache import (
    COURSE_CATALOGUE_FAMILY,
    COURSES_FAMILY,
    _backend,
    _write_family,
    _write_kind,
    cache_generation,
)

logger = logging.getLogger(__name__)

#: Bump when the shape of any cached value changes.
SHARED_PUBLIC_CACHE_VERSION = 1

#: Default lifetime; generation bumps make most entries die much earlier.
SHARED_PUBLIC_CACHE_TTL_SECONDS = 3600

_KEY_PREFIX = "anon-page:shared"
#: ``m2``: manifests from before ``prefetch=False`` listed gallery pages.
_MANIFEST_PREFIX = "anon-page:shared-manifest-m2"

#: Most keys one page's prefetch list may hold; a page reading more only
#: prefetches the first ones.
MANIFEST_MAX_KEYS = 48

#: Course pages' builder modules that read course and curriculum rows only --
#: no event, knowledge-base or synced-content table (intake 78b03d11).
#: Their values key on the course families, so an event edit or a docs sync no
#: longer empties them.  ``core.tests.test_page_cache_families`` builds
#: their values with ``SHARED_PUBLIC_FAMILY_AUDIT`` on, which fails a value
#: that reads a table of a family it does not declare.
COURSE_FAMILIES: tuple[str, ...] = (COURSE_CATALOGUE_FAMILY, COURSES_FAMILY)
BUILDER_MODULE_FAMILIES: dict[str, tuple[str, ...]] = {
    "courses.services.course_context": COURSE_FAMILIES,
    "courses.services.course_rail": COURSE_FAMILIES,
    "courses.services.curriculum_flow": COURSE_FAMILIES,
    "courses.services.module_homework": COURSE_FAMILIES,
    "courses.services.registration_campaigns": COURSE_FAMILIES,
    "courses.templatetags.attempt_rail": COURSE_FAMILIES,
    "courses.views.shared_course": COURSE_FAMILIES,
}

_MISSING = object()
_PREFETCH_MEMO_KEY = ("core.shared_public_cache", "prefetch")


def _enabled() -> bool:
    return bool(getattr(settings, "ANONYMOUS_PAGE_CACHE_ENABLED", False))


@functools.lru_cache(maxsize=1)
def migration_fingerprint() -> str:
    """A digest of every installed app's migration file names (computed once).

    A new migration is how a model's fields change, and a pickled model
    instance only loads cleanly into the fields it was pickled with.
    """

    from django.apps import apps

    names: list[str] = []
    for config in apps.get_app_configs():
        directory = os.path.join(config.path, "migrations")
        try:
            files = os.listdir(directory)
        except OSError:
            continue
        names.extend(
            f"{config.label}/{name}"
            for name in files
            if name.endswith(".py") and name != "__init__.py"
        )
    return hashlib.sha256("\n".join(sorted(names)).encode("utf-8")).hexdigest()[:12]


@functools.lru_cache(maxsize=256)
def source_digest(filename: str) -> str:
    """A digest of one source file's bytes ("" when unreadable), once per process."""

    try:
        with open(filename, "rb") as handle:
            return hashlib.sha256(handle.read()).hexdigest()[:12]
    except OSError:
        return ""


def _unwrapped(builder: Callable[..., Any] | None) -> Any:
    target: Any = builder
    for _ in range(8):
        # A partial, a decorated function or a spy wrapping a function
        # (``mock.patch(..., wraps=...)``) keys like the function inside.
        inner = (
            target.func
            if isinstance(target, functools.partial)
            else getattr(target, "__wrapped__", None) or getattr(target, "_mock_wraps", None)
        )
        if inner is None:
            break
        target = inner
    return target


def builder_fingerprint(builder: Callable[..., Any] | None) -> str:
    """A digest of the source file that defines ``builder`` ("" when unknown)."""

    target = _unwrapped(builder)
    code = getattr(target, "__code__", None)
    filename = getattr(code, "co_filename", "")
    return source_digest(filename) if filename else ""


def value_scope(builder: Callable[..., Any] | None = None) -> str:
    """The key segment naming the cached value's shape, never the release."""

    return f"{migration_fingerprint()}-{builder_fingerprint(builder)}"


def value_families(
    builder: Callable[..., Any] | None, families: tuple[str, ...] | None = None
) -> tuple[str, ...] | None:
    """The families a value reads: ``families``, its module's review, else ``None`` (all)."""

    if families is not None:
        return tuple(families)
    module = getattr(_unwrapped(builder), "__module__", None)
    return BUILDER_MODULE_FAMILIES.get(module) if module else None


def shared_public_key(
    name: str,
    parts: Iterable[Any] = (),
    bucket: str = "",
    builder: Callable[..., Any] | None = None,
    families: tuple[str, ...] | None = None,
) -> str | None:
    """The cache key for ``name``/``parts``, or ``None`` while the backend is down."""

    generation = cache_generation(value_families(builder, families))
    if generation is None:
        return None
    raw_parts = "\x1f".join(str(part) for part in parts)
    digest = hashlib.sha256(raw_parts.encode("utf-8")).hexdigest()[:32]
    return (
        f"{_KEY_PREFIX}:v{SHARED_PUBLIC_CACHE_VERSION}:{value_scope(builder)}"
        f":{generation}:{name}:{bucket}:{digest}"
    )


def _manifest_key(path: str) -> str:
    digest = hashlib.sha256(path.encode("utf-8")).hexdigest()[:32]
    return f"{_MANIFEST_PREFIX}:v{SHARED_PUBLIC_CACHE_VERSION}:{digest}"


class _Prefetch:
    """One request's prefetched shared values and its page's manifest."""

    __slots__ = ("consumed", "generation", "manifest", "manifest_key", "values")

    def __init__(self, manifest_key: str | None, generation: str | None) -> None:
        self.manifest_key = manifest_key
        self.generation = generation
        self.manifest: list[str] = []
        # Each prefetched value is handed out once: callers may mutate their
        # copy, so a second read of the same key in this request reads again.
        self.values: dict[str, Any] = {}
        self.consumed: set[str] = set()


def token_companion_keys() -> list[str]:
    """Keys ``core.page_cache`` reads together with the generation tokens: the page's manifest."""

    from core.request_cache import READ_PATH_MEMO_KEY, current_memo

    memo = current_memo()
    path = memo.get(READ_PATH_MEMO_KEY) if memo is not None else None
    if not path or not _enabled():
        return []
    return [_manifest_key(str(path))]


def _read_manifest(backend: Any, manifest_key: str) -> Any:
    """The page's manifest, read with the generation tokens when they are not read yet.

    A signed-in request skips the page-cache lookup; its first generation read
    (``core.page_cache._tokens_with_companions``) fetches the manifest too, so
    the prefetch costs no round trip of its own.
    """

    from core import page_cache
    from core.request_cache import current_memo

    page_cache.cache_generation()
    memo = current_memo()
    companions = memo.get(page_cache.COMPANION_MEMO_KEY) if memo is not None else None
    if isinstance(companions, dict) and manifest_key in companions:
        return companions[manifest_key]
    return backend.get(manifest_key)


def _prefetch(backend: Any) -> _Prefetch | None:
    """This request's prefetch, loading the page's manifest and its values once."""

    from core.request_cache import READ_PATH_MEMO_KEY, current_memo
    from core.request_phases import shared_read

    memo = current_memo()
    if memo is None:
        return None
    state = memo.get(_PREFETCH_MEMO_KEY)
    if isinstance(state, _Prefetch):
        return state
    path = memo.get(READ_PATH_MEMO_KEY)
    manifest_key = _manifest_key(str(path)) if path else None
    manifest: Any = None
    if manifest_key is not None:
        try:
            manifest = _read_manifest(backend, manifest_key)
        except Exception:  # An outage or an unreadable value: no prefetch.
            logger.warning("shared public cache manifest read failed", exc_info=True)
    generation = cache_generation() if manifest_key else None
    state = _Prefetch(manifest_key if generation else None, generation)
    memo[_PREFETCH_MEMO_KEY] = state
    keys = manifest.get("keys") if isinstance(manifest, dict) else None
    if state.manifest_key is None or not keys or manifest.get("generation") != generation:
        return state
    state.manifest = [str(key) for key in list(keys)[:MANIFEST_MAX_KEYS]]
    try:
        with shared_read():
            state.values = backend.get_many(state.manifest)
    except Exception:  # An outage or an unreadable value: read one by one.
        logger.warning("shared public cache prefetch failed", exc_info=True)
        state.values = {}
    return state


def _remember_key(backend: Any, state: _Prefetch | None, key: str) -> None:
    """Add ``key`` to the page's manifest so the next request prefetches it."""

    if (
        state is None
        or state.manifest_key is None
        or key in state.manifest
        or len(state.manifest) >= MANIFEST_MAX_KEYS
    ):
        return
    state.manifest.append(key)
    try:
        backend.set(
            state.manifest_key,
            {"generation": state.generation, "keys": list(state.manifest)},
            SHARED_PUBLIC_CACHE_TTL_SECONDS,
        )
    except Exception:
        logger.warning("shared public cache manifest store failed", exc_info=True)


def _audited_build[T](name: str, builder: Callable[[], T], families: tuple[str, ...] | None) -> T:
    """Build the value; with ``SHARED_PUBLIC_FAMILY_AUDIT`` on, check the tables it read.

    Tests turn the audit on: a scoped value that reads a table of a family it
    does not declare would stay stale after a write to that table.
    """

    if families is None or not getattr(settings, "SHARED_PUBLIC_FAMILY_AUDIT", False):
        return builder()
    import re

    from django.apps import apps
    from django.db import connection

    statements: list[str] = []

    def record(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        statements.append(sql)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(record):
        value = builder()
    family_by_table = {
        model._meta.db_table: _write_family(model)
        for model in apps.get_models(include_auto_created=True)
        if _write_kind(model) != "private"
    }
    tables = {
        table for sql in statements for table in re.findall(r'(?:FROM|JOIN)\s+"([a-z0-9_]+)"', sql)
    }
    undeclared = {
        table: family_by_table[table]
        for table in tables
        if family_by_table.get(table) is not None and family_by_table[table] not in families
    }
    if undeclared:
        raise AssertionError(
            f"shared public value {name!r} reads {undeclared} outside its families {families}"
        )
    return value


def _note(outcome: str) -> None:
    from core.request_phases import note_shared_value

    note_shared_value(hit=outcome == "hit")


def shared_public_value[T](
    name: str,
    builder: Callable[[], T],
    *,
    parts: Iterable[Any] = (),
    bucket: str = "",
    ttl: int = SHARED_PUBLIC_CACHE_TTL_SECONDS,
    prefetch: bool = True,
    families: tuple[str, ...] | None = None,
) -> T:
    """Return the public value for ``name``/``parts``, building it at most once per generation.

    ``builder`` must compute a value that is identical for every viewer; it
    receives nothing about the request on purpose.  ``prefetch=False`` keeps
    the key off the page's prefetch manifest: for a value that differs by the
    query string, so one path's manifest would otherwise fill with values the
    next request (another page) never reads.  ``families`` names the content
    families it reads (``core.page_cache.FAMILIES``; default: its module's
    ``BUILDER_MODULE_FAMILIES`` entry, else all).
    """

    if not _enabled():
        return builder()
    scope = value_families(builder, families)
    key = shared_public_key(name, parts, bucket, builder, scope)
    if key is None:
        return builder()
    backend = _backend()
    state = _prefetch(backend) if prefetch else None
    if state is not None and key in state.values:
        _note("hit")
        state.consumed.add(key)
        return state.values.pop(key)  # type: ignore[no-any-return]
    found: Any = _MISSING
    if state is None or key not in state.manifest or key in state.consumed:
        try:
            from core.request_phases import shared_read

            with shared_read():
                found = backend.get(key, _MISSING)
        except Exception:  # An outage or a value that no longer unpickles: a miss.
            logger.warning("shared public cache lookup failed name=%s", name, exc_info=True)
            found = _MISSING
        _remember_key(backend, state, key)
    if found is not _MISSING:
        _note("hit")
        return found  # type: ignore[no-any-return]
    _note("miss")
    value = _audited_build(name, builder, scope)
    try:
        backend.set(key, value, ttl)
    except Exception:  # A cache backend outage must never fail a page.
        logger.warning("shared public cache store failed name=%s", name, exc_info=True)
    if state is not None:
        state.consumed.add(key)
    return value


def store_shared_public_value[T](
    name: str,
    builder: Callable[[], T],
    *,
    parts: Iterable[Any] = (),
    bucket: str = "",
    ttl: int = SHARED_PUBLIC_CACHE_TTL_SECONDS,
    families: tuple[str, ...] | None = None,
) -> T | None:
    """Build the value for ``name``/``parts`` now and store it, replacing any entry.

    For a background refresher (``core.public_page_refresh``) that renews an
    entry before its TTL runs out, so no visitor's request pays the build.
    Returns ``None`` (and builds nothing) while the shared tier is off or down.
    """

    if not _enabled():
        return None
    scope = value_families(builder, families)
    key = shared_public_key(name, parts, bucket, builder, scope)
    if key is None:
        return None
    value = _audited_build(name, builder, scope)
    try:
        _backend().set(key, value, ttl)
    except Exception:  # A cache backend outage must never fail the refresher.
        logger.warning("shared public cache refresh failed name=%s", name, exc_info=True)
        return None
    return value
