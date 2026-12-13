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
page now remembers the values it read in a small per-page list (the prefetch
manifest, keyed by the path), and the first shared read of the next request
fetches that list together with the generation tokens (or with the page-cache
lookup) and then every value on it with one ``get_many``: two round trips for
a warm signed-in page, however many values it reads.  A value the list does
not name yet is read on its own and added to the list.  A value addressed by
the query string (one gallery page of many under one path) passes
``prefetch=False``: it is read on its own and never listed, or every
``?page=N`` would fetch the other pages' values (intake d981bebb: 5 MB per
gallery request).

The manifest lists key *templates* with the generation left out (intake
fa3ac061): each request fills in the current generation of the families the
value reads.  A bump of any family used to discard the whole list (it was
stamped with every family's generation), so in production nearly every
anonymous miss re-read its values one by one and rewrote the list once per
value.  Now a bump re-keys only the values that read the bumped family, and
the list itself is rewritten only when the page reads a value it does not
name.  Every value a request builds, and the list, are written together in
one round trip when the request ends (``core.request_cache.on_request_end``).

Every backend failure -- a value that no longer unpickles included -- fails
open to calling the builder directly.
"""

from __future__ import annotations

import functools
import hashlib
import logging
import os
import pickle
from collections.abc import Callable, Iterable
from typing import Any

from django.conf import settings

from core.page_cache import (
    ALL_FAMILIES,
    COURSE_CATALOGUE_FAMILY,
    COURSES_FAMILY,
    FAMILIES,
    _backend,
    _write_family,
    _write_kind,
    cache_generation,
    family_generation,
)

logger = logging.getLogger(__name__)

#: Bump when the shape of any cached value changes.
SHARED_PUBLIC_CACHE_VERSION = 2

#: Default lifetime; generation bumps make most entries die much earlier.
SHARED_PUBLIC_CACHE_TTL_SECONDS = 3600

#: Lifetime of a value every change to which bumps a family it is keyed on
#: (course content, an event record): the generation refreshes it, so the
#: hour-long backstop only made long-tail pages rebuild it (intake fa3ac061).
CONTENT_VALUE_TTL_SECONDS = 24 * 3600

_KEY_PREFIX = "anon-page:shared"
#: ``m2``: manifests from before ``prefetch=False`` listed gallery pages;
#: ``m3``: key templates without the generation (intake fa3ac061).
_MANIFEST_PREFIX = "anon-page:shared-manifest-m3"

#: The manifest names only keys, never values, so it may outlive any value.
MANIFEST_TTL_SECONDS = 24 * 3600

#: Delimits the generation slot of a key template (never part of a real key).
_SLOT = "\x1f"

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
    # The gallery's values read enrichment and facet rows: they add the
    # opt-in project-gallery family (intake 5dc7f3e2).
    "courses.views.site_project_gallery": ALL_FAMILIES,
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


def _family_spec(families: tuple[str, ...] | None) -> str:
    return "*" if families is None else ",".join(families)


def _spec_families(spec: str) -> tuple[str, ...] | None:
    return None if spec == "*" else tuple(part for part in spec.split(",") if part)


def _slot_spec(families: tuple[str, ...] | None, own_generation: tuple[str, ...] | None) -> str:
    if own_generation is not None:
        return "=" + ",".join(own_generation)
    return _family_spec(families)


def _key_template(
    name: str,
    parts: Iterable[Any],
    bucket: str,
    builder: Callable[..., Any] | None,
    families: tuple[str, ...] | None,
    own_generation: tuple[str, ...] | None = None,
) -> str:
    """The key with its generation slot naming the families instead of their token.

    ``own_generation`` names families whose tokens alone key the value (the
    global generation is left out), marked ``=`` in the slot.
    """

    raw_parts = "\x1f".join(str(part) for part in parts)
    digest = hashlib.sha256(raw_parts.encode("utf-8")).hexdigest()[:32]
    return (
        f"{_KEY_PREFIX}:v{SHARED_PUBLIC_CACHE_VERSION}:{value_scope(builder)}"
        f":{_SLOT}{_slot_spec(families, own_generation)}{_SLOT}:{name}:{bucket}:{digest}"
    )


def _resolve(template: str) -> str | None:
    """The live key for a template: its families' current generation in the slot."""

    head, spec, tail = template.split(_SLOT, 2)
    if spec.startswith("="):
        generation = family_generation(_spec_families(spec[1:]) or ())
    else:
        generation = cache_generation(_spec_families(spec))
    if generation is None:
        return None
    return f"{head}{generation}{tail}"


def shared_public_key(
    name: str,
    parts: Iterable[Any] = (),
    bucket: str = "",
    builder: Callable[..., Any] | None = None,
    families: tuple[str, ...] | None = None,
) -> str | None:
    """The cache key for ``name``/``parts``, or ``None`` while the backend is down."""

    return _resolve(_key_template(name, parts, bucket, builder, value_families(builder, families)))


def _manifest_key(path: str) -> str:
    digest = hashlib.sha256(path.encode("utf-8")).hexdigest()[:32]
    return f"{_MANIFEST_PREFIX}:v{SHARED_PUBLIC_CACHE_VERSION}:{digest}"


class _Prefetch:
    """One request's prefetched shared values, its page's manifest and pending writes."""

    __slots__ = (
        "consumed",
        "dirty",
        "live",
        "manifest",
        "manifest_key",
        "pending",
        "templates",
        "values",
    )

    def __init__(self, manifest_key: str | None) -> None:
        self.manifest_key = manifest_key
        # The manifest's key templates, and the live keys they resolve to now.
        self.templates: list[str] = []
        self.manifest: list[str] = []
        self.dirty = False
        # Templates this request read, or whose value the prefetch found: a
        # rewritten manifest keeps only these, so templates of values that no
        # longer exist (a builder changed in a release) do not pile up.
        self.live: set[str] = set()
        # Each prefetched value is handed out once: callers may mutate their
        # copy, so a second read of the same key in this request reads again.
        self.values: dict[str, Any] = {}
        self.consumed: set[str] = set()
        # Values built by this request, pickled when built, written when it ends.
        self.pending: dict[str, tuple[bytes, int]] = {}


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

    from core.request_cache import READ_PATH_MEMO_KEY, current_memo, on_request_end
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
    if manifest_key is not None and cache_generation() is None:
        manifest_key = None
    state = _Prefetch(manifest_key)
    memo[_PREFETCH_MEMO_KEY] = state
    on_request_end(_PREFETCH_MEMO_KEY, lambda: _flush(backend, state))
    templates = manifest.get("keys") if isinstance(manifest, dict) else None
    if state.manifest_key is None or not isinstance(templates, list) or not templates:
        return state
    for template in templates[:MANIFEST_MAX_KEYS]:
        if not isinstance(template, str) or template.count(_SLOT) != 2:
            continue
        key = _resolve(template)
        if key is None:
            return state
        state.templates.append(template)
        state.manifest.append(key)
    if not state.manifest:
        return state
    try:
        with shared_read():
            state.values = backend.get_many(state.manifest)
    except Exception:  # An outage or an unreadable value: read one by one.
        logger.warning("shared public cache prefetch failed", exc_info=True)
        state.values = {}
    state.live.update(
        template
        for template, key in zip(state.templates, state.manifest, strict=True)
        if key in state.values
    )
    return state


def _remember_key(state: _Prefetch | None, key: str, template: str) -> None:
    """Add ``template`` to the page's manifest so the next request prefetches it."""

    if state is None or state.manifest_key is None or key in state.manifest:
        return
    state.manifest.append(key)
    if template in state.templates:
        return
    if len(state.templates) >= MANIFEST_MAX_KEYS:
        # Full: make room by dropping what this request neither read nor found.
        state.templates = [listed for listed in state.templates if listed in state.live]
        if len(state.templates) >= MANIFEST_MAX_KEYS:
            return
    state.templates.append(template)
    state.dirty = True


def _store(backend: Any, state: _Prefetch | None, key: str, value: Any, ttl: int) -> None:
    """Store a built value: with the request's other writes when it ends, else now."""

    if state is not None:
        try:
            state.pending[key] = (pickle.dumps(value, pickle.HIGHEST_PROTOCOL), ttl)
            return
        except Exception:  # Not picklable here: the backend reports it as before.
            pass
    try:
        backend.set(key, value, ttl)
    except Exception:  # A cache backend outage must never fail a page.
        logger.warning("shared public cache store failed key=%s", key, exc_info=True)


def take_flush_items() -> dict[str, tuple[bytes, int]]:
    """This request's buffered writes, cleared so the end callback writes nothing twice.

    ``core.page_cache.store_response`` steals the built shared values (and the
    grown manifest) and stores them together with the page entry in one round
    trip, instead of one write for the page now and one for the values when
    the request ends.  Values built after the steal buffer again and still go
    out at request end.
    """

    from core.request_cache import current_memo

    memo = current_memo()
    state = memo.get(_PREFETCH_MEMO_KEY) if memo is not None else None
    if not isinstance(state, _Prefetch):
        return {}
    items = dict(state.pending)
    state.pending = {}
    if state.dirty and state.manifest_key is not None:
        kept = [template for template in state.templates if template in state.live]
        manifest = {"keys": kept[:MANIFEST_MAX_KEYS]}
        try:
            items[state.manifest_key] = (
                pickle.dumps(manifest, pickle.HIGHEST_PROTOCOL),
                MANIFEST_TTL_SECONDS,
            )
        except Exception:  # Not picklable here: the end write reports it as before.
            pass
        else:
            state.dirty = False
    return items


def _flush(backend: Any, state: _Prefetch) -> None:
    """Write the request's built values and, when it grew, its manifest: one round trip."""

    items = dict(state.pending)
    state.pending = {}
    if state.dirty and state.manifest_key is not None:
        kept = [template for template in state.templates if template in state.live]
        manifest = {"keys": kept[:MANIFEST_MAX_KEYS]}
        items[state.manifest_key] = (
            pickle.dumps(manifest, pickle.HIGHEST_PROTOCOL),
            MANIFEST_TTL_SECONDS,
        )
        state.dirty = False
    if not items:
        return
    try:
        write = getattr(backend, "set_many_pickled", None)
        if callable(write):
            write(items)
            return
        by_ttl: dict[int, dict[str, Any]] = {}
        for key, (blob, ttl) in items.items():
            by_ttl.setdefault(ttl, {})[key] = pickle.loads(blob)
        for ttl, values in by_ttl.items():
            backend.set_many(values, ttl)
    except Exception:  # A cache backend outage must never fail a page.
        logger.warning("shared public cache flush failed", exc_info=True)


#: Request-memo key for explicitly batch-prefetched ``prefetch=False`` values.
#: Separate from the page's prefetch state (``_Prefetch``) so a gallery
#: selection's values never join its manifest, and their builds keep the
#: immediate store the gallery tests pin.
_BATCH_MEMO_KEY = ("core.shared_public_cache", "batch")


def _take_batched(key: str) -> Any:
    """A batch-prefetched value for ``key``, handed out once, else ``_MISSING``."""

    from core.request_cache import current_memo

    memo = current_memo()
    held = memo.get(_BATCH_MEMO_KEY) if memo is not None else None
    if not held:
        return _MISSING
    return held.pop(key, _MISSING)


def prefetch_shared_public_many(
    specs: Iterable[
        tuple[
            str,
            Iterable[Any],
            str,
            Callable[..., Any] | None,
            tuple[str, ...] | None,
            tuple[str, ...] | None,
        ]
    ],
) -> None:
    """Read several ``prefetch=False`` values for this request in one round trip.

    Each spec is ``(name, parts, bucket, builder, families, own_generation)``
    exactly as a later ``shared_public_value`` call would pass them (the
    builder only fixes the value's scope, so any callable defined in the same
    file keys the same).  The keys resolve with the request's memoized
    generation (no round trip) and one ``get_many`` loads them; each later
    ``shared_public_value`` for a listed key is served without its own ``GET``.
    Listed templates never join the page's prefetch manifest: a gallery path
    still carries many filter sets, and the next request (another selection)
    must not fetch this one's values.  Outside a request this does nothing.
    """

    from core.request_cache import current_memo

    if not _enabled():
        return
    items = list(specs)
    if not items:
        return
    memo = current_memo()
    if memo is None:
        return
    backend = _backend()
    # The batch resolves keys with the request's memoized generation (no round
    # trip); the page's manifest prefetch is untouched.
    keys: list[str] = []
    for name, parts, bucket, builder, families, own_generation in items:
        scope = value_families(builder, families)
        template = _key_template(name, parts, bucket, builder, scope, own_generation)
        key = _resolve(template)
        if key is None:
            continue
        held = memo.get(_BATCH_MEMO_KEY)
        if isinstance(held, dict) and key in held:
            continue
        keys.append(key)
    if not keys:
        return
    try:
        from core.request_phases import shared_read

        with shared_read():
            found = backend.get_many(keys)
    except Exception:  # An outage or an unreadable value: read one by one.
        logger.warning("shared public cache batch prefetch failed", exc_info=True)
        return
    if not found:
        return
    held = memo.setdefault(_BATCH_MEMO_KEY, {})
    for key, value in found.items():
        held[key] = value


def _audited_build[T](name: str, builder: Callable[[], T], families: tuple[str, ...] | None) -> T:
    """Build the value; with ``SHARED_PUBLIC_FAMILY_AUDIT`` on, check the tables it read.

    Tests turn the audit on: a scoped value that reads a table of a family it
    does not declare would stay stale after a write to that table.
    """

    if not getattr(settings, "SHARED_PUBLIC_FAMILY_AUDIT", False):
        return builder()
    # An unscoped value keys on the default families: it must not read an
    # opt-in family's table either (intake 5dc7f3e2).
    declared = FAMILIES if families is None else families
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
        if family_by_table.get(table) is not None and family_by_table[table] not in declared
    }
    if undeclared:
        raise AssertionError(
            f"shared public value {name!r} reads {undeclared} outside its families {declared}"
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
    own_generation: tuple[str, ...] | None = None,
) -> T:
    """Return the public value for ``name``/``parts``, building it at most once per generation.

    ``builder`` must compute a value that is identical for every viewer; it
    receives nothing about the request on purpose.  ``prefetch=False`` keeps
    the key off the page's prefetch manifest: for a value that differs by the
    query string, so one path's manifest would otherwise fill with values the
    next request (another page) never reads.  ``families`` names the content
    families it reads (``core.page_cache.FAMILIES``; default: its module's
    ``BUILDER_MODULE_FAMILIES`` entry, else all).  ``own_generation`` keys the
    value on those families' tokens alone, not the global generation, so an
    article, settings or other-family write leaves it.
    """

    if not _enabled():
        return builder()
    scope = value_families(builder, families)
    template = _key_template(name, parts, bucket, builder, scope, own_generation)
    key = _resolve(template)
    if key is None:
        return builder()
    backend = _backend()
    # ``prefetch=False`` values stay off the page's manifest entirely: they
    # vary by the query string, so one path's list would otherwise fill with
    # values the next request never reads.  They still ride an explicit batch
    # prefetch (``prefetch_shared_public_many``) through a separate memo, and
    # their builds are stored at once, exactly as before.
    if not prefetch:
        batched = _take_batched(key)
        if batched is not _MISSING:
            _note("hit")
            return batched
        try:
            from core.request_phases import shared_read

            with shared_read():
                found = backend.get(key, _MISSING)
        except Exception:  # An outage or a value that no longer unpickles: a miss.
            logger.warning("shared public cache lookup failed name=%s", name, exc_info=True)
            found = _MISSING
        if found is not _MISSING:
            _note("hit")
            return found  # type: ignore[no-any-return]
        _note("miss")
        value = _audited_build(name, builder, scope)
        _store(backend, None, key, value, ttl)
        return value
    state = _prefetch(backend)
    if state is not None:
        state.live.add(template)
    if state is not None and key in state.values:
        _note("hit")
        state.consumed.add(key)
        return state.values.pop(key)  # type: ignore[no-any-return]
    if state is not None and key in state.pending:
        # Built earlier in this request and not written yet: a fresh copy.
        _note("hit")
        return pickle.loads(state.pending[key][0])  # type: ignore[no-any-return]
    found = _MISSING
    if state is None or key not in state.manifest or key in state.consumed:
        try:
            from core.request_phases import shared_read

            with shared_read():
                found = backend.get(key, _MISSING)
        except Exception:  # An outage or a value that no longer unpickles: a miss.
            logger.warning("shared public cache lookup failed name=%s", name, exc_info=True)
            found = _MISSING
        _remember_key(state, key, template)
    if found is not _MISSING:
        _note("hit")
        return found  # type: ignore[no-any-return]
    _note("miss")
    value = _audited_build(name, builder, scope)
    _store(backend, state, key, value, ttl)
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
