"""Per-request memoization for catalogue stamps and derived reads.

Public pages fan out to many small readers (``content.catalogue``,
``content.wiki_reader``, ``content.docs_reader``, ``events.queries``,
``content.event_content``) that each re-derive the same cheap aggregate
"stamp" (``COUNT(*)``/``MAX(updated_at)``) binding their process-local
``lru_cache`` entries.  A single homepage render recomputed the same stamp
dozens of times: ~35-50 stamp queries per page, each a database round trip
on production Postgres.

This module holds one dict per request, carried on a :class:`ContextVar` so
async and threaded servers both isolate it.  Readers memoize only the
*stamp* (and the small fully-derived tuples built from already-cached rows),
never the records themselves: the existing ``lru_cache`` entries stay the
content authority and their stamp-keyed invalidation contract is unchanged.
A sync still moves the stamp, and the next request rebuilds instead of
serving stale pages.

Outside a request (management commands, tests calling readers directly) the
context holds no dict and every reader behaves exactly as before: one live
aggregate per call.  That keeps the cache-binding tests' semantics -- a
write followed by a read in the same process sees fresh data -- while
requests collapse dozens of duplicate aggregates into one per source.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable
from contextvars import ContextVar, Token
from typing import Any

#: The active request's memo dict, or ``None`` outside a request.  The
#: middleware (``core.middleware.RequestCacheMiddleware``) binds a fresh dict
#: at the start of every request and resets it afterwards, so entries never
#: cross requests, workers, or tests.
_request_memo: ContextVar[dict[Hashable, Any] | None] = ContextVar("dtc_request_memo", default=None)


#: Memo key holding the request's path for a ``GET``/``HEAD`` (absent otherwise);
#: ``core.shared_public_cache`` keys its per-page prefetch list on it.
READ_PATH_MEMO_KEY = ("core.request_cache", "read_path")


def bind_request_memo(read_path: str | None = None) -> Token:
    """Bind a fresh memo dict for one request; reset it with the token.

    ``read_path`` is the path of a ``GET``/``HEAD`` request, if any.
    """

    return _request_memo.set({READ_PATH_MEMO_KEY: read_path} if read_path else {})


#: Memo key holding callbacks to run once when the request's memo is released.
_END_CALLBACKS_MEMO_KEY = ("core.request_cache", "end_callbacks")


def on_request_end(key: Hashable, callback: Callable[[], None]) -> bool:
    """Run ``callback`` once when this request's memo is released.

    ``key`` deduplicates: a second registration under the same key is a
    no-op.  Returns ``False`` (and registers nothing) outside a request, so
    the caller does its work at once instead.  ``core.shared_public_cache``
    writes a request's built values and its page's prefetch manifest here in
    one round trip instead of one write per value (intake fa3ac061).
    """

    memo = _request_memo.get()
    if memo is None:
        return False
    callbacks = memo.setdefault(_END_CALLBACKS_MEMO_KEY, {})
    callbacks.setdefault(key, callback)
    return True


def reset_request_memo(token: Token) -> None:
    """Run the request's end callbacks, then release its memo dict."""

    memo = _request_memo.get()
    callbacks = memo.pop(_END_CALLBACKS_MEMO_KEY, None) if memo is not None else None
    try:
        for callback in (callbacks or {}).values():
            try:
                callback()
            except Exception:  # An end-of-request write must never fail the response.
                import logging

                logging.getLogger(__name__).warning("request end callback failed", exc_info=True)
    finally:
        _request_memo.reset(token)


def memoized[T](key: Hashable, compute: Callable[[], T]) -> T:
    """Return the memoized value for ``key``, computing and storing it once."""

    memo = _request_memo.get()
    if memo is None:
        return compute()
    if key not in memo:
        memo[key] = compute()
    return memo[key]  # type: ignore[no-any-return]


def current_memo() -> dict[Hashable, Any] | None:
    """Return the active request's memo dict, or ``None`` outside a request."""

    return _request_memo.get()
