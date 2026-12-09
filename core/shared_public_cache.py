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

* the key carries the page-cache invalidation generation, so any committed
  content write orphans every entry exactly as it orphans the anonymous pages;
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

from core.page_cache import _backend, cache_generation

logger = logging.getLogger(__name__)

#: Bump when the shape of any cached value changes.
SHARED_PUBLIC_CACHE_VERSION = 1

#: Default lifetime; generation bumps make most entries die much earlier.
SHARED_PUBLIC_CACHE_TTL_SECONDS = 3600

_KEY_PREFIX = "anon-page:shared"

_MISSING = object()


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


def builder_fingerprint(builder: Callable[..., Any] | None) -> str:
    """A digest of the source file that defines ``builder`` ("" when unknown)."""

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
    code = getattr(target, "__code__", None)
    filename = getattr(code, "co_filename", "")
    return source_digest(filename) if filename else ""


def value_scope(builder: Callable[..., Any] | None = None) -> str:
    """The key segment naming the cached value's shape, never the release."""

    return f"{migration_fingerprint()}-{builder_fingerprint(builder)}"


def shared_public_key(
    name: str,
    parts: Iterable[Any] = (),
    bucket: str = "",
    builder: Callable[..., Any] | None = None,
) -> str | None:
    """The cache key for ``name``/``parts``, or ``None`` while the backend is down."""

    generation = cache_generation()
    if generation is None:
        return None
    raw_parts = "\x1f".join(str(part) for part in parts)
    digest = hashlib.sha256(raw_parts.encode("utf-8")).hexdigest()[:32]
    return (
        f"{_KEY_PREFIX}:v{SHARED_PUBLIC_CACHE_VERSION}:{value_scope(builder)}"
        f":{generation}:{name}:{bucket}:{digest}"
    )


def shared_public_value[T](
    name: str,
    builder: Callable[[], T],
    *,
    parts: Iterable[Any] = (),
    bucket: str = "",
    ttl: int = SHARED_PUBLIC_CACHE_TTL_SECONDS,
) -> T:
    """Return the public value for ``name``/``parts``, building it at most once per generation.

    ``builder`` must compute a value that is identical for every viewer; it
    receives nothing about the request on purpose.
    """

    if not _enabled():
        return builder()
    key = shared_public_key(name, parts, bucket, builder)
    if key is None:
        return builder()
    backend = _backend()
    try:
        found = backend.get(key, _MISSING)
    except Exception:  # An outage or a value that no longer unpickles: a miss.
        logger.warning("shared public cache lookup failed name=%s", name, exc_info=True)
        found = _MISSING
    if found is not _MISSING:
        return found
    value = builder()
    try:
        backend.set(key, value, ttl)
    except Exception:  # A cache backend outage must never fail a page.
        logger.warning("shared public cache store failed name=%s", name, exc_info=True)
    return value


def store_shared_public_value[T](
    name: str,
    builder: Callable[[], T],
    *,
    parts: Iterable[Any] = (),
    bucket: str = "",
    ttl: int = SHARED_PUBLIC_CACHE_TTL_SECONDS,
) -> T | None:
    """Build the value for ``name``/``parts`` now and store it, replacing any entry.

    For a background refresher (``core.public_page_refresh``) that renews an
    entry before its TTL runs out, so no visitor's request pays the build.
    Returns ``None`` (and builds nothing) while the shared tier is off or down.
    """

    if not _enabled():
        return None
    key = shared_public_key(name, parts, bucket, builder)
    if key is None:
        return None
    value = builder()
    try:
        _backend().set(key, value, ttl)
    except Exception:  # A cache backend outage must never fail the refresher.
        logger.warning("shared public cache refresh failed name=%s", name, exc_info=True)
        return None
    return value
