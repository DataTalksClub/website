"""Read-through session and user cache for signed-in ``GET /`` (intake d9d79ee0).

``SessionMiddleware`` and ``AuthenticationMiddleware`` otherwise execute two
standby PostgreSQL queries (``django_session`` and ``accounts_user`` joined to
``accounts_ext_identitystate`` and ``courses_learnerprofile``) outside the view
on every signed-in ``GET /``.  Under standby PgBouncer contention during
crawler misses or content syncs those two queries reached 127-340 ms
(``non_view`` 202-481 ms) even when ``member_home_cache`` hit.

This module caches the verified ``(session_data, user, identity, profile)``
snapshot for ``/``, ``/unified/``, ``/accounts/settings/`` and the signed Q&A
room polls (``/events/<id>/<slug>/qna/api/questions/``, intake da007371) in
``CACHES["default"]`` behind a per-user
generation token (``home-auth:v1:user-gen:<id>``), and coalesces its verification
with ``cached_member_home_context`` into a single ``default.get_many`` round
trip so a warm signed-in ``GET /`` executes zero SQL statements and one Redis
``MGET`` (the settings page keeps only its four feature-section reads; a warm
signed Q&A poll keeps its existing zero-SQL poll answer).

Safety and invalidation:
* Active only when ``settings.ANONYMOUS_PAGE_CACHE_ENABLED`` is enabled, on
  ``GET``/``HEAD`` requests to ``/``, ``/unified/``, ``/accounts/settings/``
  and the Q&A room poll route.
* Never caches inactive, quarantined, absorbed, or impersonated sessions, nor
  sessions holding unconsumed session-stored flash messages (``_messages``).
* Re-verifies ``HASH_SESSION_KEY`` with ``constant_time_compare`` against
  ``user.get_session_auth_hash()``, ``user.is_active``, and
  ``identity_state_eligible(user)`` on every hit.
* Bumps ``user-gen`` immediately (and ``on_commit``) on ``User``,
  ``IdentityState``, ``AccountIdentityAlias``, ``AccountIdentityQuarantine``,
  ``LearnerProfile``, and ``User`` group/permission writes, on
  ``user_logged_out``, and at the end of any authenticated request that wrote
  to the primary database (covering ``QuerySet.update()`` endpoints such as
  ``POST /accounts/home/dismiss/``).
* Honours ``READ_YOUR_OWN_WRITES_COOKIE`` (``_dtc_rw``): a pinned request
  bypasses the cached entry unless the entry explicitly vouches for that exact
  WAL LSN (populated by post-redirect background pre-warming in production).
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import (
    BACKEND_SESSION_KEY,
    HASH_SESSION_KEY,
    SESSION_KEY,
    get_user_model,
)
from django.core.cache import caches
from django.core.signals import setting_changed
from django.db import close_old_connections, connections, transaction
from django.dispatch import receiver
from django.http import HttpRequest, HttpResponse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.utils.functional import LazyObject

from core.db_router import (
    READ_YOUR_OWN_WRITES_COOKIE,
    _is_write_sql,
    replica_has_replayed,
    replica_reads,
)

logger = logging.getLogger(__name__)

HOME_AUTH_CACHE_VERSION = 1
HOME_AUTH_SESSION_TTL = 300
_USER_GEN_TTL_SECONDS = 7 * 24 * 3600
_HOME_READ_PATHS = frozenset({"/", "/unified/"})
#: Reads that may hydrate the verified session+auth snapshot: the member home
#: paths plus the account settings page.  The settings page consumes the same
#: verified ``(session, user, identity, profile)`` snapshot but never the
#: member-home context, so only ``_HOME_READ_PATHS`` also prefetches those
#: lookup keys into its batched cache read.
_AUTH_SNAPSHOT_READ_PATHS = _HOME_READ_PATHS | {"/accounts/settings/"}
#: Signed Q&A room polls reuse the same verified snapshot (intake da007371).
#: A live room re-polls every few seconds per viewer, and every signed poll
#: otherwise pays the ``django_session`` + ``accounts_user`` standby reads
#: even when the poll itself answers 304 with zero view SQL.  The shape is
#: pinned to route ``public-event-qna-questions`` (``content/public_urls.py``)
#: by ``event_qna.tests.test_qna_poll_cache`` so a route change cannot
#: silently orphan it; the participant cookie, not the session, carries the
#: room identity, so the snapshot stays a pure auth read here.
_QNA_POLL_PATH_RE = re.compile(r"/events/[1-9][0-9]*/[-a-zA-Z0-9_]+/qna/api/questions/")
_SAFE_METHODS = frozenset({"GET", "HEAD"})
_IMPERSONATION_KEYS = frozenset({"loginas_from_user", "_loginas_original_user"})
_AUTH_SNAPSHOT_WRITE_TABLES = (
    "accounts_user",
    "accounts_ext_identitystate",
    "accounts_ext_accountidentityalias",
    "accounts_ext_accountidentityquarantine",
    "courses_learnerprofile",
)

PREFETCHED_HOME_LOOKUP_MEMO_KEY = "core.home_auth.prefetched_member_home_lookup"
RESOLVED_USER_AUTH_GEN_MEMO_KEY = "core.home_auth.resolved_user_gen"
_INCOMING_SESSION_MEMO_KEY = "core.home_auth.incoming_session_key"
_SERVED_FROM_CACHE_MEMO_KEY = "core.home_auth.served_from_cache"

_HINT_MAX_ENTRIES = 2048
_hint_lock = threading.Lock()
_SESSION_USER_HINTS: OrderedDict[str, tuple[int, str]] = OrderedDict()

_prewarm_lock = threading.Lock()
_PREWARM_POOL: ThreadPoolExecutor | None = None


def _enabled() -> bool:
    return bool(getattr(settings, "ANONYMOUS_PAGE_CACHE_ENABLED", False))


def _backend() -> Any:
    return caches["default"]


def _session_cache_key(session_key: str) -> str:
    digest = hashlib.sha256(session_key.encode("utf-8")).hexdigest()[:40]
    return f"home-auth:v{HOME_AUTH_CACHE_VERSION}:sess:{digest}"


def user_auth_gen_key(user_id: Any) -> str:
    return f"home-auth:v{HOME_AUTH_CACHE_VERSION}:user-gen:{user_id}"


def _auth_shape() -> str:
    from core.shared_public_cache import migration_fingerprint

    return migration_fingerprint()


def clear_home_auth_local_state() -> None:
    with _hint_lock:
        _SESSION_USER_HINTS.clear()


@receiver(setting_changed)
def _on_setting_changed(sender: object, setting: str = "", **kwargs: object) -> None:
    del sender, kwargs
    if setting in {"CACHES", "ANONYMOUS_PAGE_CACHE_ENABLED"}:
        clear_home_auth_local_state()


def _get_user_hint(sess_cache_key: str) -> tuple[int, str] | None:
    with _hint_lock:
        hint = _SESSION_USER_HINTS.get(sess_cache_key)
        if hint is not None:
            _SESSION_USER_HINTS.move_to_end(sess_cache_key)
        return hint


def _set_user_hint(sess_cache_key: str, user_id: int, email_normalized: str = "") -> None:
    with _hint_lock:
        _SESSION_USER_HINTS[sess_cache_key] = (user_id, email_normalized)
        _SESSION_USER_HINTS.move_to_end(sess_cache_key)
        while len(_SESSION_USER_HINTS) > _HINT_MAX_ENTRIES:
            _SESSION_USER_HINTS.popitem(last=False)


def _drop_user_hint(sess_cache_key: str) -> None:
    with _hint_lock:
        _SESSION_USER_HINTS.pop(sess_cache_key, None)


def _snapshot_model(instance: Any) -> dict[str, Any]:
    return {
        field.attname: getattr(instance, field.attname) for field in instance._meta.concrete_fields
    }


def _hydrate_model(model_cls: type[Any], attrs: dict[str, Any]) -> Any:
    obj = model_cls(**attrs)
    obj._state.adding = False
    obj._state.db = "default"
    return obj


def _is_impersonated_dict(session_data: dict[str, Any]) -> bool:
    return any(key in session_data for key in _IMPERSONATION_KEYS)


def _serialize_eligible_user(user: Any) -> dict[str, Any] | None:
    from accounts.identity_resolution import identity_state_eligible
    from accounts_ext.models import IdentityState, identity_state_of, identity_state_row
    from courses.models.learner_profile import learner_profile_for

    user_model = get_user_model()
    if (
        not isinstance(user, user_model)
        or getattr(user, "pk", None) is None
        or not getattr(user, "is_authenticated", False)
        or not getattr(user, "is_active", False)
    ):
        return None
    if identity_state_of(user) == IdentityState.States.ABSORBED:
        return None
    if not identity_state_eligible(user):
        return None

    identity = identity_state_row(user)
    profile = learner_profile_for(user)
    return {
        "user": _snapshot_model(user),
        "identity": _snapshot_model(identity) if identity is not None else None,
        "profile": _snapshot_model(profile) if profile is not None else None,
    }


def _hydrate_verified_user(
    payload: dict[str, Any],
    session_data: dict[str, Any],
) -> Any | None:
    from accounts.identity_resolution import identity_state_eligible
    from accounts_ext.models import IdentityState, identity_state_of
    from courses.models.learner_profile import LearnerProfile

    raw_user = payload.get("user")
    if not isinstance(raw_user, dict):
        return None
    user_model = get_user_model()
    try:
        user = _hydrate_model(user_model, raw_user)
        raw_identity = payload.get("identity")
        identity = (
            _hydrate_model(IdentityState, raw_identity) if isinstance(raw_identity, dict) else None
        )
        raw_profile = payload.get("profile")
        profile = (
            _hydrate_model(LearnerProfile, raw_profile) if isinstance(raw_profile, dict) else None
        )
        IdentityState.user.field.remote_field.set_cached_value(user, identity)
        LearnerProfile.user.field.remote_field.set_cached_value(user, profile)
    except Exception:
        return None

    if user.pk is None or not user.is_active:
        return None
    if str(session_data.get(SESSION_KEY, "")) != str(user.pk):
        return None
    backend_path = session_data.get(BACKEND_SESSION_KEY)
    if backend_path not in settings.AUTHENTICATION_BACKENDS:
        return None
    session_hash = session_data.get(HASH_SESSION_KEY)
    if not isinstance(session_hash, str) or not constant_time_compare(
        session_hash, user.get_session_auth_hash()
    ):
        return None
    if identity_state_of(user) == IdentityState.States.ABSORBED:
        return None
    if not identity_state_eligible(user):
        return None
    user.backend = backend_path
    return user


def forget_home_auth_session(session_key: str | None) -> None:
    if not session_key:
        return
    sess_cache_key = _session_cache_key(session_key)
    _drop_user_hint(sess_cache_key)
    if not _enabled():
        return
    try:
        _backend().delete(sess_cache_key)
    except Exception:
        logger.warning("home auth session cache delete failed", exc_info=True)


def batch_profile_generation(user_id: int) -> tuple[str, int] | None:
    """Include a committed profile change in the caller's Redis batch.

    The raw-SQL write watcher would otherwise repeat this invalidation on
    response. Authentication changes still use the synchronous signal path.
    """
    from core.request_cache import current_memo

    memo = current_memo()
    if not _enabled() or memo is None:
        return None
    memo.setdefault("_home_auth_bumped_users", set()).add(user_id)
    return user_auth_gen_key(user_id), _USER_GEN_TTL_SECONDS


def bump_home_auth_user(user_id: Any) -> None:
    """Invalidate every cached ``GET /`` session snapshot belonging to ``user_id``."""

    if user_id is None or not _enabled():
        return
    from courses.services.member_home_cache import is_request_created_user

    if is_request_created_user(user_id):
        return
    uid = int(user_id)
    from core.request_cache import current_memo

    memo = current_memo()
    if memo is not None:
        bumped = memo.setdefault("_home_auth_bumped_users", set())
        if uid not in bumped:
            bumped.add(uid)
            try:
                _backend().set(user_auth_gen_key(uid), uuid.uuid4().hex, _USER_GEN_TTL_SECONDS)
            except Exception:
                logger.warning("home auth user generation bump failed", exc_info=True)
        if transaction.get_connection().in_atomic_block:
            pending = memo.get("_home_auth_on_commit")
            if not isinstance(pending, dict):
                pending = {"user_ids": set(), "scheduled": False}
                memo["_home_auth_on_commit"] = pending
            pending["user_ids"].add(uid)
            if not pending["scheduled"]:
                pending["scheduled"] = True

                def _flush_on_commit() -> None:
                    pending["scheduled"] = False
                    commit_ids = list(pending["user_ids"])
                    pending["user_ids"].clear()
                    if not commit_ids:
                        return
                    try:
                        if len(commit_ids) == 1:
                            _backend().set(
                                user_auth_gen_key(commit_ids[0]),
                                uuid.uuid4().hex,
                                _USER_GEN_TTL_SECONDS,
                            )
                        else:
                            _backend().set_many(
                                {user_auth_gen_key(cid): uuid.uuid4().hex for cid in commit_ids},
                                _USER_GEN_TTL_SECONDS,
                            )
                    except Exception:
                        logger.warning("home auth user generation bump failed", exc_info=True)

                transaction.on_commit(_flush_on_commit)
        return

    def _bump() -> None:
        try:
            _backend().set(user_auth_gen_key(uid), uuid.uuid4().hex, _USER_GEN_TTL_SECONDS)
        except Exception:
            logger.warning("home auth user generation bump failed", exc_info=True)

    _bump()
    if transaction.get_connection().in_atomic_block:
        transaction.on_commit(_bump)


def _validate_entry_envelope(
    entry: Any,
    *,
    now_ts: float,
    rw_cookie: str,
) -> dict[str, Any] | None:
    if not isinstance(entry, dict):
        return None
    if entry.get("shape") != _auth_shape():
        return None
    expire_ts = entry.get("expire_ts")
    if not isinstance(expire_ts, (int, float)) or expire_ts <= now_ts:
        return None
    if rw_cookie:
        if rw_cookie == "1" or entry.get("covered_lsn") != rw_cookie:
            return None
    session_data = entry.get("session_data")
    if (
        not isinstance(session_data, dict)
        or "_messages" in session_data
        or _is_impersonated_dict(session_data)
    ):
        return None
    return entry


def _apply_cached_auth_to_request(
    request: HttpRequest,
    *,
    entry: dict[str, Any],
    user: Any,
    memo: dict[Any, Any] | None,
) -> None:
    session = getattr(request, "session", None)
    if session is not None:
        session._session_cache = dict(entry["session_data"])  # type: ignore[attr-defined]
    request._cached_user = user  # type: ignore[attr-defined]
    request.user = user
    if memo is not None:
        memo[_SERVED_FROM_CACHE_MEMO_KEY] = True
        studio_flags = entry.get("studio_flags")
        if (
            isinstance(studio_flags, tuple)
            and len(studio_flags) == 2
            and isinstance(studio_flags[0], bool)
            and isinstance(studio_flags[1], bool)
        ):
            memo[f"accounts.navigation.studio_flags:{user.pk}"] = studio_flags


def _store_session_auth_snapshot(
    *,
    session_key: str,
    session_data: dict[str, Any],
    expire_ts: float,
    user: Any,
    user_gen: str,
    studio_flags: tuple[bool, bool] | None = None,
    covered_lsn: str = "",
) -> bool:
    if not session_key or "_messages" in session_data or _is_impersonated_dict(session_data):
        return False
    if SESSION_KEY not in session_data or HASH_SESSION_KEY not in session_data:
        return False
    serialized = _serialize_eligible_user(user)
    if serialized is None:
        return False
    remaining = int(expire_ts - time.time())
    ttl = min(HOME_AUTH_SESSION_TTL, remaining)
    if ttl <= 0:
        return False
    sess_cache_key = _session_cache_key(session_key)
    entry: dict[str, Any] = {
        "shape": _auth_shape(),
        "user_id": int(user.pk),
        "user_gen": user_gen,
        "expire_ts": float(expire_ts),
        "session_data": dict(session_data),
        "payload": serialized,
        "studio_flags": studio_flags,
        "covered_lsn": covered_lsn,
    }
    try:
        _backend().set(sess_cache_key, entry, ttl)
        email_norm = str(getattr(user, "email", "") or "").strip().lower()
        _set_user_hint(sess_cache_key, int(user.pk), email_norm)
        return True
    except Exception:
        logger.warning("home auth session cache write failed", exc_info=True)
        return False


def _is_qna_poll_read(path: str) -> bool:
    """Whether ``path`` is a signed Q&A room poll (safe methods only upstream)."""

    return _QNA_POLL_PATH_RE.fullmatch(path) is not None


def _is_auth_snapshot_read(path: str) -> bool:
    """Whether a safe request to ``path`` may hydrate the verified snapshot."""

    return path in _AUTH_SNAPSHOT_READ_PATHS or _is_qna_poll_read(path)


def _seeds_auth_snapshot(path: str, status_code: int) -> bool:
    """Whether a completed live read may store the verified snapshot.

    Any snapshot path's 200 may seed.  A conditional Q&A poll resolves the
    same session and user and then answers 304, so its 304 seeds the same
    snapshot — otherwise every poller would pay the two auth reads again as
    soon as the snapshot's rolling TTL lapsed.  Errors never seed.
    """

    if status_code == 200:
        return True
    return status_code == 304 and _is_qna_poll_read(path)


class HomeSessionAuthCacheMiddleware:
    """Resolve warm signed-in snapshot-path sessions from Redis with zero SQL.

    The snapshot paths (``/``, ``/unified/``, ``/accounts/settings/`` and the
    Q&A room polls) skip the session and joined user reads on a verified cache
    hit; the account settings page then pays only its own four feature-section
    reads and a warm signed Q&A poll stays a zero-SQL 304/200 end to end.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if not _enabled():
            return self.get_response(request)

        session_cookie_name = getattr(settings, "SESSION_COOKIE_NAME", "sessionid")
        session_key = request.COOKIES.get(session_cookie_name, "")
        from core.request_cache import current_memo

        memo = current_memo()
        if memo is not None and session_key:
            memo[_INCOMING_SESSION_MEMO_KEY] = session_key

        path = request.path_info
        is_auth_read = (
            bool(session_key) and request.method in _SAFE_METHODS and _is_auth_snapshot_read(path)
        )
        wrote_auth_table = False

        def _watch_writes(execute: Any, sql: Any, params: Any, many: bool, context: Any) -> Any:
            nonlocal wrote_auth_table
            if not wrote_auth_table and _is_write_sql(sql):
                sql_text = sql if isinstance(sql, str) else str(sql)
                if any(table in sql_text for table in _AUTH_SNAPSHOT_WRITE_TABLES):
                    wrote_auth_table = True
            return execute(sql, params, many, context)

        if not is_auth_read:
            with connections["default"].execute_wrapper(_watch_writes):
                response = self.get_response(request)
            if wrote_auth_table:
                resolved_user = getattr(request, "_cached_user", None)
                if (
                    resolved_user is not None
                    and getattr(resolved_user, "is_authenticated", False)
                    and getattr(resolved_user, "pk", None) is not None
                ):
                    bump_home_auth_user(resolved_user.pk)
            return response

        served = self._try_hydrate_from_cache(
            request,
            session_key=session_key,
            memo=memo,
            prefetch_home=path in _HOME_READ_PATHS,
        )
        with connections["default"].execute_wrapper(_watch_writes):
            response = self.get_response(request)
        if wrote_auth_table:
            resolved_user = getattr(request, "_cached_user", None)
            if (
                resolved_user is not None
                and getattr(resolved_user, "is_authenticated", False)
                and getattr(resolved_user, "pk", None) is not None
            ):
                bump_home_auth_user(resolved_user.pk)
        elif not served and _seeds_auth_snapshot(path, response.status_code):
            self._maybe_store_after_live_read(
                request,
                session_key=session_key,
                memo=memo,
            )
        return response

    def _try_hydrate_from_cache(
        self,
        request: HttpRequest,
        *,
        session_key: str,
        memo: dict[Any, Any] | None,
        prefetch_home: bool,
    ) -> bool:
        from courses.services.member_home_cache import (
            collect_member_home_lookup_for_user_id,
            fetch_batched_home_keys,
        )

        now = timezone.now()
        now_ts = now.timestamp()
        rw_cookie = request.COOKIES.get(READ_YOUR_OWN_WRITES_COOKIE, "")
        if rw_cookie == "1":
            return False

        backend = _backend()
        sess_cache_key = _session_cache_key(session_key)
        hint = _get_user_hint(sess_cache_key)

        if hint is not None:
            hint_uid, hint_email = hint
            gen_key = user_auth_gen_key(hint_uid)
            if prefetch_home:
                mh_plan = collect_member_home_lookup_for_user_id(
                    memo, now, hint_uid, email_normalized=hint_email
                )
                lookup_keys = [sess_cache_key, gen_key, *mh_plan.lookup_keys]
                deferred_keys = mh_plan.deferred_keys
            else:
                mh_plan = None
                lookup_keys = [sess_cache_key, gen_key]
                deferred_keys = frozenset()
            found = fetch_batched_home_keys(backend, lookup_keys, deferred_keys=deferred_keys)
            entry = _validate_entry_envelope(
                found.get(sess_cache_key),
                now_ts=now_ts,
                rw_cookie=rw_cookie,
            )
            if entry is None or entry.get("user_id") != hint_uid:
                _drop_user_hint(sess_cache_key)
                return False
            live_gen = found.get(gen_key) or ""
            if entry.get("user_gen", "") != live_gen:
                _drop_user_hint(sess_cache_key)
                return False
            payload = entry.get("payload")
            if not isinstance(payload, dict):
                _drop_user_hint(sess_cache_key)
                return False
            user = _hydrate_verified_user(payload, entry["session_data"])
            if user is None:
                _drop_user_hint(sess_cache_key)
                return False
            _apply_cached_auth_to_request(request, entry=entry, user=user, memo=memo)
            if prefetch_home and memo is not None:
                memo[PREFETCHED_HOME_LOOKUP_MEMO_KEY] = (hint_uid, now, found, mh_plan)
            return True

        try:
            raw_entry = backend.get(sess_cache_key)
        except Exception:
            logger.warning("home auth session cache read failed", exc_info=True)
            return False
        entry = _validate_entry_envelope(raw_entry, now_ts=now_ts, rw_cookie=rw_cookie)
        if entry is None:
            return False
        uid = entry.get("user_id")
        if not isinstance(uid, int):
            return False
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            return False
        raw_user_attrs = payload.get("user")
        raw_email = raw_user_attrs.get("email", "") if isinstance(raw_user_attrs, dict) else ""
        email_norm = str(raw_email or "").strip().lower()
        gen_key = user_auth_gen_key(uid)
        if prefetch_home:
            mh_plan = collect_member_home_lookup_for_user_id(
                memo, now, uid, email_normalized=email_norm
            )
            lookup_keys = [gen_key, *mh_plan.lookup_keys]
            deferred_keys = mh_plan.deferred_keys
        else:
            mh_plan = None
            lookup_keys = [gen_key]
            deferred_keys = frozenset()
        found = fetch_batched_home_keys(backend, lookup_keys, deferred_keys=deferred_keys)
        live_gen = found.get(gen_key) or ""
        if entry.get("user_gen", "") != live_gen:
            return False
        user = _hydrate_verified_user(payload, entry["session_data"])
        if user is None:
            return False
        _set_user_hint(sess_cache_key, uid, email_norm)
        _apply_cached_auth_to_request(request, entry=entry, user=user, memo=memo)
        if prefetch_home and memo is not None:
            memo[PREFETCHED_HOME_LOOKUP_MEMO_KEY] = (uid, now, found, mh_plan)
        return True

    def _maybe_store_after_live_read(
        self,
        request: HttpRequest,
        *,
        session_key: str,
        memo: dict[Any, Any] | None,
    ) -> None:
        session = getattr(request, "session", None)
        if (
            session is None
            or getattr(session, "modified", False)
            or getattr(session, "empty", False)
            or getattr(session, "session_key", None) != session_key
        ):
            return
        user = getattr(request, "_cached_user", None) or getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return
        try:
            session_data = dict(session._get_session(no_load=True))  # type: ignore[attr-defined]
            if not session_data:
                return
            expire_ts = session.get_expiry_date().timestamp()
        except Exception:
            return

        user_gen: str | None = None
        studio_flags: tuple[bool, bool] | None = None
        if memo is not None:
            raw_gen = memo.get(RESOLVED_USER_AUTH_GEN_MEMO_KEY)
            if isinstance(raw_gen, str):
                user_gen = raw_gen
            cached_flags = memo.get(f"accounts.navigation.studio_flags:{user.pk}")
            if isinstance(cached_flags, tuple) and len(cached_flags) == 2:
                studio_flags = (bool(cached_flags[0]), bool(cached_flags[1]))
        if user_gen is None:
            try:
                user_gen = _backend().get(user_auth_gen_key(user.pk)) or ""
            except Exception:
                return
        _store_session_auth_snapshot(
            session_key=session_key,
            session_data=session_data,
            expire_ts=expire_ts,
            user=user,
            user_gen=user_gen,
            studio_flags=studio_flags,
        )


def _is_home_redirect_location(location: str) -> bool:
    if not location:
        return False
    parsed = urlsplit(location)
    if parsed.query:
        return False
    return parsed.path in {"/", "/unified/"}


def prewarm_home_for_redirect(
    *,
    user_id: int,
    session_key: str | None,
    session_data: dict[str, Any] | None,
    expire_ts: float | None,
    rw_cookie: str = "",
) -> bool:
    """Warm ``HomeSessionAuthCache`` and ``member_home_cache`` for a ``302 -> /`` redirect."""

    if not _enabled() or not user_id:
        return False
    from django.test import RequestFactory

    from accounts.backends import DurableAccountBackend
    from accounts.navigation import _studio_navigation_flags
    from core.request_cache import bind_request_memo, reset_request_memo
    from courses.services.member_home import _member_context
    from courses.services.member_home_cache import cached_member_home_context

    lsn = rw_cookie.upper().replace("-", "/") if rw_cookie and rw_cookie != "1" else ""
    use_standby = not rw_cookie or (bool(lsn) and replica_has_replayed(lsn, wait_seconds=0.06))
    covered_lsn = rw_cookie if (rw_cookie and rw_cookie != "1") else ""

    token = bind_request_memo("/")
    try:
        if use_standby:
            with replica_reads():
                user = DurableAccountBackend().get_user(user_id)
                if user is None:
                    return False
                req = RequestFactory().get("/")
                req.user = user
                cached_member_home_context(user, lambda: _member_context(req))
                studio_flags = _studio_navigation_flags(user) if user.is_staff else (False, False)
        else:
            user = DurableAccountBackend().get_user(user_id)
            if user is None:
                return False
            req = RequestFactory().get("/")
            req.user = user
            cached_member_home_context(user, lambda: _member_context(req))
            studio_flags = _studio_navigation_flags(user) if user.is_staff else (False, False)

        if session_key and isinstance(session_data, dict) and expire_ts is not None:
            try:
                user_gen = _backend().get(user_auth_gen_key(user.pk)) or ""
            except Exception:
                user_gen = ""
            _store_session_auth_snapshot(
                session_key=session_key,
                session_data=session_data,
                expire_ts=expire_ts,
                user=user,
                user_gen=user_gen,
                studio_flags=studio_flags,
                covered_lsn=covered_lsn,
            )
        return True
    except Exception:
        logger.warning("home redirect prewarm failed", exc_info=True)
        return False
    finally:
        reset_request_memo(token)


def _submit_production_prewarm(
    *,
    user_id: int,
    session_key: str | None,
    session_data: dict[str, Any] | None,
    expire_ts: float | None,
    rw_cookie: str,
) -> None:
    global _PREWARM_POOL
    with _prewarm_lock:
        if _PREWARM_POOL is None:
            _PREWARM_POOL = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="dtc-home-prewarm",
            )
        pool = _PREWARM_POOL

    def _job() -> None:
        close_old_connections()
        try:
            prewarm_home_for_redirect(
                user_id=user_id,
                session_key=session_key,
                session_data=session_data,
                expire_ts=expire_ts,
                rw_cookie=rw_cookie,
            )
        finally:
            close_old_connections()

    try:
        pool.submit(_job)
    except Exception:
        pass


class HomeAuthLifecycleMiddleware:
    """Keep cached ``GET /`` sessions coherent across writes, rotations, and ``302 -> /``.

    Sits outside ``ReadReplicaMiddleware`` and ``SessionMiddleware`` so its
    response pass sees the committed cycled session key and ``_dtc_rw`` cookie.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if not _enabled():
            return self.get_response(request)

        session_cookie_name = getattr(settings, "SESSION_COOKIE_NAME", "sessionid")
        incoming_key = request.COOKIES.get(session_cookie_name, "")
        response = self.get_response(request)

        session = getattr(request, "session", None)
        outgoing_key = getattr(session, "session_key", None) if session is not None else None
        session_changed = bool(
            session is not None
            and (
                getattr(session, "modified", False)
                or getattr(session, "empty", False)
                or (incoming_key and outgoing_key != incoming_key)
            )
        )
        resolved_user = getattr(request, "_cached_user", None)
        resolved_uid = (
            int(resolved_user.pk)
            if resolved_user is not None
            and getattr(resolved_user, "is_authenticated", False)
            and getattr(resolved_user, "pk", None) is not None
            else None
        )
        session_empty = bool(session is not None and getattr(session, "empty", False))
        if (
            incoming_key
            and session_changed
            and (
                session_empty
                or (outgoing_key == incoming_key and resolved_uid is not None)
                or _get_user_hint(_session_cache_key(incoming_key)) is not None
            )
        ):
            forget_home_auth_session(incoming_key)
            if outgoing_key and session_empty and outgoing_key != incoming_key:
                forget_home_auth_session(outgoing_key)

        if (
            getattr(settings, "ENVIRONMENT", "") == "production"
            and response.status_code in {301, 302, 303}
            and _is_home_redirect_location(response.headers.get("Location", ""))
        ):
            session_data: dict[str, Any] | None = None
            expire_ts: float | None = None
            if session is not None and outgoing_key and not getattr(session, "empty", False):
                try:
                    raw_cache = getattr(session, "_session_cache", None)
                    if isinstance(raw_cache, dict) and raw_cache:
                        session_data = dict(raw_cache)
                        expire_ts = session.get_expiry_date().timestamp()
                except Exception:
                    session_data = None
                    expire_ts = None
            # Django login installs its principal on request.user while
            # _cached_user may still hold the viewer from before sign-in.
            # Use the saved session to confirm this eager principal without
            # resolving lazy authentication. Warm member data only: delayed
            # work must never repopulate a new login's revoked auth snapshot.
            principal = getattr(request, "user", None)
            if (
                resolved_uid is None
                and session_data is not None
                and not issubclass(type(principal), LazyObject)
                and isinstance(principal, get_user_model())
                and principal.pk is not None
                and str(session_data.get(SESSION_KEY, "")) == str(principal.pk)
            ):
                resolved_uid = int(principal.pk)
                outgoing_key = None
                session_data = None
                expire_ts = None
            if resolved_uid is None:
                return response
            rw_morsel = response.cookies.get(READ_YOUR_OWN_WRITES_COOKIE)
            rw_val = rw_morsel.value if rw_morsel is not None else ""
            _submit_production_prewarm(
                user_id=resolved_uid,
                session_key=outgoing_key,
                session_data=session_data,
                expire_ts=expire_ts,
                rw_cookie=rw_val,
            )

        return response


def _on_user_model_write(sender: Any, instance: Any, **kwargs: Any) -> None:
    del sender
    update_fields = kwargs.get("update_fields")
    if update_fields and set(update_fields) == {"last_login"}:
        return
    bump_home_auth_user(getattr(instance, "pk", None))


def _on_user_fk_write(sender: Any, instance: Any, **kwargs: Any) -> None:
    del sender, kwargs
    bump_home_auth_user(getattr(instance, "user_id", None))


def _on_alias_write(sender: Any, instance: Any, **kwargs: Any) -> None:
    del sender, kwargs
    bump_home_auth_user(getattr(instance, "source_user_id", None))
    bump_home_auth_user(getattr(instance, "survivor_id", None))


def _on_quarantine_write(sender: Any, instance: Any, **kwargs: Any) -> None:
    del sender, kwargs
    for uid in getattr(instance, "source_user_ids", None) or ():
        if isinstance(uid, int):
            bump_home_auth_user(uid)


def _on_user_m2m_write(sender: Any, instance: Any, action: str = "", **kwargs: Any) -> None:
    del sender
    if not action.startswith("post_"):
        return
    if kwargs.get("reverse"):
        for pk in kwargs.get("pk_set") or ():
            bump_home_auth_user(pk)
    else:
        bump_home_auth_user(getattr(instance, "pk", None))


def _on_session_write(sender: Any, instance: Any, **kwargs: Any) -> None:
    del sender, kwargs
    forget_home_auth_session(getattr(instance, "session_key", None))


def _on_user_logged_out(sender: Any, request: Any = None, user: Any = None, **kwargs: Any) -> None:
    del sender, kwargs
    if request is not None:
        session = getattr(request, "session", None)
        forget_home_auth_session(getattr(session, "session_key", None))
        session_cookie_name = getattr(settings, "SESSION_COOKIE_NAME", "sessionid")
        forget_home_auth_session(getattr(request, "COOKIES", {}).get(session_cookie_name))
    if user is not None and getattr(user, "pk", None) is not None:
        bump_home_auth_user(user.pk)


def connect_home_auth_invalidation() -> None:
    """Connect model and auth signals that invalidate cached ``GET /`` auth snapshots."""

    from django.apps import apps
    from django.contrib.auth.signals import user_logged_out
    from django.db.models.signals import m2m_changed, post_delete, post_save

    user_model = get_user_model()
    for sig in (post_save, post_delete):
        sig.connect(
            _on_user_model_write,
            sender=user_model,
            dispatch_uid=f"home-auth:{sig is post_save}:user",
        )
    for m2m_attr in ("groups", "user_permissions"):
        descriptor = getattr(user_model, m2m_attr, None)
        through = getattr(descriptor, "through", None)
        if through is not None:
            m2m_changed.connect(
                _on_user_m2m_write,
                sender=through,
                dispatch_uid=f"home-auth:m2m:{m2m_attr}",
            )

    for label in ("accounts_ext.IdentityState", "courses.LearnerProfile"):
        try:
            model = apps.get_model(label)
        except LookupError:
            continue
        for sig in (post_save, post_delete):
            sig.connect(
                _on_user_fk_write,
                sender=model,
                dispatch_uid=f"home-auth:{sig is post_save}:{label}",
            )

    try:
        alias_model = apps.get_model("accounts_ext", "AccountIdentityAlias")
    except LookupError:
        alias_model = None
    if alias_model is not None:
        for sig in (post_save, post_delete):
            sig.connect(
                _on_alias_write,
                sender=alias_model,
                dispatch_uid=f"home-auth:{sig is post_save}:alias",
            )

    try:
        quarantine_model = apps.get_model("accounts_ext", "AccountIdentityQuarantine")
    except LookupError:
        quarantine_model = None
    if quarantine_model is not None:
        for sig in (post_save, post_delete):
            sig.connect(
                _on_quarantine_write,
                sender=quarantine_model,
                dispatch_uid=f"home-auth:{sig is post_save}:quarantine",
            )

    for label in ("sessions.Session", "accounts.UserSession"):
        try:
            model = apps.get_model(label)
        except LookupError:
            continue
        post_delete.connect(
            _on_session_write,
            sender=model,
            dispatch_uid=f"home-auth:delete:{label}",
        )

    user_logged_out.connect(
        _on_user_logged_out,
        dispatch_uid="home-auth:user_logged_out",
    )
