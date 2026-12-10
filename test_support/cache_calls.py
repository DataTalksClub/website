"""Count cache operations a request makes (intake 2a615bbd).

Production logs ``cache_n``: Redis round trips per request.  Tests run on
``LocMemCache``/``DatabaseCache``, so this helper counts the public cache API
calls instead (one ``get``/``get_many``/``set``/``add``/``incr``/... is one
round trip on Redis).  Composite helpers that Django builds out of other calls
(``get_or_set`` is ``get`` + ``add``) are counted as their parts, as on Redis.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest import mock

from django.core.cache import caches

#: The cache API methods that are one round trip on Redis.
COUNTED_METHODS = (
    "get",
    "get_many",
    "set",
    "set_many",
    "add",
    "incr",
    "decr",
    "delete",
    "delete_many",
    "has_key",
    "touch",
)

ALIASES = ("default", "anonymous_pages")


class CacheCalls:
    """Calls seen while ``count_cache_calls`` was active, as ``alias.method``."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        #: The key (or first key) of each call, for failure messages.
        self.keys: list[str] = []

    @property
    def total(self) -> int:
        return len(self.calls)

    def by_method(self) -> Counter[str]:
        return Counter(self.calls)

    def __repr__(self) -> str:
        detail = ", ".join(
            f"{call} {key[:60]}" for call, key in zip(self.calls, self.keys, strict=True)
        )
        return f"CacheCalls({self.total}: {detail})"


@contextmanager
def count_cache_calls(aliases: tuple[str, ...] = ALIASES) -> Iterator[CacheCalls]:
    """Count each top-level cache call on ``aliases`` (nested calls once)."""

    seen = CacheCalls()
    depth = [0]
    patches: list[Any] = []
    for alias in aliases:
        backend = caches[alias]
        for name in COUNTED_METHODS:
            original = getattr(backend, name)

            def wrapper(
                *args: Any, _o: Any = original, _n: str = f"{alias}.{name}", **kw: Any
            ) -> Any:
                if depth[0] == 0:
                    seen.calls.append(_n)
                    first = args[0] if args else ""
                    if isinstance(first, dict):
                        first = next(iter(first), "")
                    elif isinstance(first, (list, tuple)):
                        first = first[0] if first else ""
                    seen.keys.append(str(first))
                depth[0] += 1
                try:
                    return _o(*args, **kw)
                finally:
                    depth[0] -= 1

            patches.append(mock.patch.object(backend, name, wrapper))
    for patch in patches:
        patch.start()
    try:
        yield seen
    finally:
        for patch in reversed(patches):
            patch.stop()
