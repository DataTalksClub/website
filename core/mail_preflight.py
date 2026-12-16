"""Read verification mail metadata with the signed-in member, for one policy check."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from django.db.models import Subquery
from django.db.models.functions import Coalesce, JSONObject

from core.db_router import request_has_written
from core.request_cache import current_memo


@dataclass(frozen=True)
class _Setting:
    value_type: str
    value: Any


@dataclass(frozen=True)
class _Snapshot:
    using: str
    purpose: str
    version: int
    dry_run: _Setting | None


_ACTIVE = object()


@lru_cache(maxsize=8)
def mail_annotations(purpose: str) -> dict[str, Any]:
    """Uncorrelated expressions only. No user or query result is cached."""
    from community_base.config.models import Setting

    from core.models import MailTemplatePublication, OperationalSetting

    def stored(model):
        return Subquery(
            model.objects.filter(key="relay.transactional_dry_run")
            .order_by()
            .values(row=JSONObject(value_type="value_type", value="value"))[:1]
        )

    return {
        "_mail_dry_run": Coalesce(stored(Setting), stored(OperationalSetting)),
        "_mail_version": Subquery(
            MailTemplatePublication.objects.filter(key=purpose).order_by().values("version")[:1]
        ),
    }


def remember_preflight(user: Any, purpose: str, *, guest: bool = False) -> None:
    """Keep the read in its original request only, never on a reusable user."""
    if not hasattr(user, "_mail_dry_run"):
        return
    row = user._mail_dry_run
    version = user._mail_version
    del user._mail_dry_run, user._mail_version
    memo = current_memo()
    if memo is None:
        return
    memo[(_Snapshot, None if guest else user.pk, purpose)] = _Snapshot(
        user._state.db,
        purpose,
        1 if version is None else version,
        _Setting(**row) if row is not None else None,
    )


@contextmanager
def use_preflight(user: Any, purpose: str) -> Iterator[None]:
    """Consume only once, before writes, without populating process caches."""
    memo = current_memo()
    if memo is None:
        yield
        return
    snapshot = memo.pop((_Snapshot, user.pk if user is not None else None, purpose), None)
    if snapshot is None:
        yield
        return
    memo[_ACTIVE] = snapshot
    try:
        yield
    finally:
        memo.pop(_ACTIVE, None)


def current_preflight(using: str) -> _Snapshot | None:
    memo = current_memo()
    snapshot: _Snapshot | None = memo.get(_ACTIVE) if memo else None
    if snapshot is None or snapshot.using != using or request_has_written():
        return None
    return snapshot
