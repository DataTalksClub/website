"""Read-replica database router with read-your-own-writes preservation.

Routes ORM reads to the ``replica`` database alias (e.g. a local streaming
standby) only inside safe HTTP ``GET``/``HEAD`` requests that have not written
to the database and do not carry a recent-write cookie.  All writes, unsafe
HTTP methods, background workers, and management commands stay on ``default``.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

from django.conf import settings
from django.http import HttpRequest, HttpResponse

READ_YOUR_OWN_WRITES_COOKIE = "_dtc_rw"
READ_YOUR_OWN_WRITES_PIN_SECONDS = 5
_SAFE_METHODS = frozenset({"GET", "HEAD"})

_use_replica: ContextVar[bool] = ContextVar("db_router_use_replica", default=False)
_wrote_in_request: ContextVar[bool] = ContextVar("db_router_wrote_in_request", default=False)


class PrimaryReplicaRouter:
    """Route safe reads to ``replica`` while preserving read-your-own-writes."""

    def db_for_read(self, model: type[Any], **hints: Any) -> str:
        if "replica" in settings.DATABASES and _use_replica.get() and not _wrote_in_request.get():
            return "replica"
        return "default"

    def db_for_write(self, model: type[Any], **hints: Any) -> str:
        _wrote_in_request.set(True)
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


class ReadReplicaMiddleware:
    """Enable replica reads for safe requests and pin recent writers to primary."""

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
            response = self.get_response(request)
            wrote = _wrote_in_request.get()
        finally:
            _use_replica.reset(token_use)
            _wrote_in_request.reset(token_wrote)

        if not is_safe or wrote:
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
