"""Read-replica database router with read-your-own-writes preservation.

Routes ORM reads to the ``replica`` database alias (e.g. a local streaming
standby) only inside safe HTTP ``GET``/``HEAD`` requests that have not written
to the database and do not carry a recent-write cookie.  All writes, unsafe
HTTP methods, background workers, and management commands stay on ``default``.
Only a request that actually wrote sets the recent-write cookie; an unsafe
request that changed nothing reads from ``default`` but does not pin the
visitor's next requests there.

"Has written" means a data-changing statement actually ran on ``default``
(seen by an execute wrapper), not that Django asked for the write alias:
``get_or_create`` asks for it for its lookup too, and a homework page GET that
merely found the learner's existing draft used to move the rest of its reads
to the remote primary and pin the learner's next GETs there for 5 s.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from django.conf import settings
from django.db import connections
from django.http import HttpRequest, HttpResponse

READ_YOUR_OWN_WRITES_COOKIE = "_dtc_rw"
READ_YOUR_OWN_WRITES_PIN_SECONDS = 5
_SAFE_METHODS = frozenset({"GET", "HEAD"})

_use_replica: ContextVar[bool] = ContextVar("db_router_use_replica", default=False)
_wrote_in_request: ContextVar[bool] = ContextVar("db_router_wrote_in_request", default=False)


# Statements that never change data; anything else run on ``default`` during
# a request counts as a write (conservative: WITH, COPY, DDL all pin).
_READ_ONLY_PREFIXES = ("SELECT", "SAVEPOINT", "RELEASE", "ROLLBACK", "SHOW", "SET ", "EXPLAIN")


def _is_write_sql(sql: Any) -> bool:
    head = str(sql).lstrip()[:12].upper()
    return not head.startswith(_READ_ONLY_PREFIXES)


def _mark_writes(execute: Any, sql: Any, params: Any, many: bool, context: Any) -> Any:
    """Execute wrapper on ``default``: note a real write before it runs."""

    if not _wrote_in_request.get() and _is_write_sql(sql):
        _wrote_in_request.set(True)
    return execute(sql, params, many, context)


class PrimaryReplicaRouter:
    """Route safe reads to ``replica`` while preserving read-your-own-writes."""

    def db_for_read(self, model: type[Any], **hints: Any) -> str:
        if (
            "replica" in settings.DATABASES
            and _use_replica.get()
            and not _wrote_in_request.get()
            and not connections["default"].in_atomic_block
        ):
            return "replica"
        return "default"

    def db_for_write(self, model: type[Any], **hints: Any) -> str:
        return "default"

    def allow_relation(self, obj1: Any, obj2: Any, **hints: Any) -> bool | None:
        db_set = {"default", "replica"}
        if obj1._state.db in db_set and obj2._state.db in db_set:
            return True
        return None

    def allow_migrate(
        self,
        db: str,
        app_label: str,
        model_name: str | None = None,
        **hints: Any,
    ) -> bool:
        return db == "default"


@contextmanager
def replica_reads() -> Iterator[None]:
    """Read slow-changing configuration from ``replica`` inside any request.

    Unsafe requests (``POST``) read everything from the primary, which in
    production is a WireGuard round trip away (p50 ~6 ms, p90 ~29 ms), while
    the standby is local.  A view wraps reads of rows that a visitor's own
    request never writes -- campaign and course configuration -- in this
    block so they come from the standby, as they already do on ``GET``.

    The block is inert once the request has written, inside a transaction,
    or when no replica is configured, so read-your-own-writes and every
    idempotency or uniqueness check outside the block stay on the primary.
    """

    if (
        "replica" not in settings.DATABASES
        or _wrote_in_request.get()
        or connections["default"].in_atomic_block
    ):
        yield
        return
    token = _use_replica.set(True)
    try:
        yield
    finally:
        _use_replica.reset(token)


class ReadReplicaMiddleware:
    """Enable replica reads for safe requests and pin clients that just wrote to primary."""

    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if "replica" not in settings.DATABASES:
            return self.get_response(request)

        is_safe = request.method in _SAFE_METHODS
        has_rw_pin = request.COOKIES.get(READ_YOUR_OWN_WRITES_COOKIE) == "1"
        token_use = _use_replica.set(is_safe and not has_rw_pin)
        token_wrote = _wrote_in_request.set(False)
        try:
            with connections["default"].execute_wrapper(_mark_writes):
                response = self.get_response(request)
            wrote = _wrote_in_request.get()
        finally:
            _use_replica.reset(token_use)
            _wrote_in_request.reset(token_wrote)

        # Pin only a client whose request actually wrote: an unsafe request
        # that changed nothing (a rejected form, a 400 from a JSON endpoint,
        # the OAuth start POST) has no write to read back, and pinning it
        # sent that visitor's next page views to the remote primary for 5 s
        # (intake fd400b73: a browser timezone the server rejects re-posted
        # on every page view and pinned each following navigation).
        if wrote:
            response.set_cookie(
                READ_YOUR_OWN_WRITES_COOKIE,
                "1",
                max_age=READ_YOUR_OWN_WRITES_PIN_SECONDS,
                httponly=True,
                samesite="Lax",
                path="/",
                secure=request.is_secure(),
            )
        return response
