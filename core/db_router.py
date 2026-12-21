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

The pin cookie carries the primary's WAL position (``pg_current_wal_lsn()``)
taken after the request's writes committed.  A later safe request that brings
it asks the local standby once whether it has replayed that far; if it has,
every write the visitor made is already visible there, so the request reads
from the standby instead of making each of its ~10 reads a WireGuard round
trip to the primary (intake 5ab8e48c: about half of the signed-in
``/courses/<slug>`` renders were pinned this way, p50 ~100 ms of primary SQL
each).  The standby is usually caught up within a few ms.  A cookie value of
``"1"`` (no position known, or a non-PostgreSQL database) pins as before.

Asking once still costs one standby round trip per page view in the burst
after a write, and the burst usually re-shows the same position (intake
61a4d1af: about half of signed-in ``/courses/<slug>`` renders arrive
pinned).  So the first request that verifies a pin stores it in a second
short-lived cookie (``_dtc_rwv``); a later request whose pin is at or below
the stored mark skips the poll and reads from the standby at once.  Standby
replay positions never move backwards on one host, so the verifying poll
already proved the write visible; a newer write still polls once, and a
poll that answers False leaves the mark alone (fail closed).

A few ``POST`` routes (``DB_REPLICA_UNTIL_WRITE_URL_NAMES``) read from the
standby until their first write, like a ``GET`` (intake df83d0ef): the
homework step save reads the session, user, homework, submission and draft
before its one ``UPDATE``, and each of those reads was a primary round trip
(p50 ~21 ms, p95 ~90-120 ms).  The same pin check applies, everything inside
a transaction stays on the primary, and so does every read after the first
write.
"""

from __future__ import annotations

import logging
import math
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from django.conf import settings
from django.db import connections
from django.http import HttpRequest, HttpResponse
from django.urls import Resolver404, resolve
from django.utils.functional import SimpleLazyObject

READ_YOUR_OWN_WRITES_COOKIE = "_dtc_rw"
READ_YOUR_OWN_WRITES_PIN_SECONDS = 5
_SAFE_METHODS = frozenset({"GET", "HEAD"})
_PLAIN_PIN = "1"
# ``pg_lsn`` text form: two hex numbers of up to 8 digits each.
_LSN_RE = re.compile(r"[0-9A-F]{1,8}/[0-9A-F]{1,8}")
# Give an immediate post-write course navigation a bounded chance to stay on
# the local standby before paying for remote primary authentication reads.
# Production replay lag measured from commit (intake 61a4d1af, 14 Dec 2026):
# p50 9 ms, p90 76 ms, p95 104 ms, max 131 ms.  The old single 25 ms sleep
# sent about one post-registration family GET in three to the primary (two
# WireGuard reads each); polling in one standby statement waits only as long
# as replay actually takes, up to this bound.
_COURSE_FAMILY_REPLAY_GRACE_SECONDS = 0.15
#: Interval between replay checks inside the one waiting standby statement.
_REPLAY_POLL_SECONDS = 0.005

#: The highest WAL position this worker has already seen the standby replay
#: (intake 61a4d1af).  A pinned safe GET polls the standby once per fresh
#: LSN; every later request carrying the same (or an older) pin skips the
#: poll instead of paying one standby round trip per page view -- about half
#: of signed-in ``/courses/<slug>`` renders arrive pinned, almost all of them
#: re-showing an LSN an earlier request on this worker already verified.
#: Standby replay positions never move backwards on one host, so a skipped
#: poll reads exactly what the verifying poll proved was there.  A poll that
#: answers False simply does not advance the mark (fail closed); workers
#: restart on every deploy, which bounds its life.  Tests reset it via
#: :func:`reset_verified_replay_lsn`.
_VERIFIED_REPLAY_LSN: int | None = None


def _parse_lsn(value: str) -> int | None:
    """The WAL position as one integer, or ``None`` when it is not an LSN."""

    try:
        high, low = value.upper().replace("-", "/").split("/")
        return (int(high, 16) << 32) | int(low, 16)
    except (ValueError, AttributeError):
        return None


def reset_verified_replay_lsn() -> None:
    """Forget the worker's verified replay position (tests only)."""

    global _VERIFIED_REPLAY_LSN
    _VERIFIED_REPLAY_LSN = None


logger = logging.getLogger(__name__)

_use_replica: ContextVar[bool | SimpleLazyObject] = ContextVar(
    "db_router_use_replica", default=False
)
_wrote_in_request: ContextVar[bool] = ContextVar("db_router_wrote_in_request", default=False)
_pin_after_write: ContextVar[bool] = ContextVar("db_router_pin_after_write", default=True)
# The primary's WAL position after this request's last write, when
# ``caught_up_replica_reads`` already read it; the pin cookie reuses it.
_committed_lsn: ContextVar[str | None] = ContextVar("db_router_committed_lsn", default=None)


# Statements that never change data; anything else run on ``default`` during
# a request counts as a write (conservative: WITH, COPY, DDL all pin).
_READ_ONLY_PREFIXES = ("SELECT", "SAVEPOINT", "RELEASE", "ROLLBACK", "SHOW", "SET ", "EXPLAIN")


def _is_write_sql(sql: Any) -> bool:
    # PostgreSQL's compiler wraps each part of a UNION in parentheses
    # ("(SELECT ...) UNION (SELECT ...)"); that read is not a write
    # (intake 921b7eb3: the sign-up's identity lookup pinned the rest of
    # every OAuth callback to the primary).
    head = str(sql).lstrip().lstrip("(").lstrip()[:12].upper()
    return not head.startswith(_READ_ONLY_PREFIXES)


def _mark_writes(execute: Any, sql: Any, params: Any, many: bool, context: Any) -> Any:
    """Execute wrapper on ``default``: note a real write before it runs."""

    if _pin_after_write.get() and _is_write_sql(sql):
        if not _wrote_in_request.get():
            _wrote_in_request.set(True)
        if _committed_lsn.get() is not None:
            # A position read before this write cannot vouch for it.
            _committed_lsn.set(None)
    return execute(sql, params, many, context)


@contextmanager
def aggregate_counter_write() -> Iterator[None]:
    """Write operator-only counts without pinning the visitor's next read."""
    token = _pin_after_write.set(False)
    try:
        yield
    finally:
        _pin_after_write.reset(token)


def request_has_written() -> bool:
    """Whether the current request already ran a data-changing statement on ``default``.

    Readers that reuse a per-request snapshot (``core.request_cache``) check
    this first: a snapshot loaded before the request's own write is stale.
    """

    return _wrote_in_request.get()


class PrimaryReplicaRouter:
    """Route safe reads to ``replica`` while preserving read-your-own-writes."""

    def db_for_read(self, model: type[Any], **hints: Any) -> str:
        if (
            "replica" in settings.DATABASES
            and not _wrote_in_request.get()
            and not connections["default"].in_atomic_block
            and _use_replica.get()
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


@contextmanager
def post_write_standby_reads() -> Iterator[None]:
    """Read tables this request never writes from the standby, after its write.

    ``replica_reads()`` goes inert once the request has written, so a
    post-save signal that reads an untouched table (the leaderboard's public
    enrollments on a welcome profile write) would pay a primary round trip.
    This request wrote the profile/user row, never enrollments or projects,
    and the route started on the standby (``_use_replica``): those rows are
    exactly as fresh on the standby as at request start.  When the request
    started pinned (lagging standby) or runs in a transaction, the block is
    inert and the reads stay on the primary.
    """

    if (
        "replica" not in settings.DATABASES
        or not _use_replica.get()
        or connections["default"].in_atomic_block
    ):
        yield
        return
    token = _wrote_in_request.set(False)
    try:
        yield
    finally:
        _wrote_in_request.reset(token)


@contextmanager
def caught_up_replica_reads() -> Iterator[None]:
    """Read the standby again once it has replayed this request's own writes.

    A safe request that wrote reads everything after its first write from the
    primary, so its render (site settings, navigation, menus) pays a WireGuard
    round trip per query (intake 8fe34533: three per confirm-link render).
    After the writes committed, one primary query for the WAL position (the
    pin cookie needs it anyway and reuses it) and one local standby query
    tell whether the standby already shows them; if it does, reads inside
    the block go to the standby with read-your-own-writes intact.  If it does
    not, or the request was not reading the standby, nothing changes.  A write
    inside the block moves the following reads back to the primary.
    """

    if (
        "replica" not in settings.DATABASES
        or not _use_replica.get()
        or not _wrote_in_request.get()
        or connections["default"].in_atomic_block
    ):
        yield
        return
    # A write that folded its own LSN (data-modifying WITH ... RETURNING
    # pg_current_wal_insert_lsn(), intake 00087aae) already proved this
    # position: reuse it instead of a separate ``SELECT pg_current_wal_lsn()``
    # round trip.  The pin cookie reuses it the same way.
    lsn = _committed_lsn.get() or primary_wal_lsn()
    if lsn is None or not replica_has_replayed(lsn):
        yield
        return
    _committed_lsn.set(lsn)
    token = _wrote_in_request.set(False)
    try:
        yield
    finally:
        _wrote_in_request.reset(token)


def _postgres(alias: str) -> bool:
    return alias in settings.DATABASES and connections[alias].vendor == "postgresql"


def primary_wal_lsn() -> str | None:
    """The primary's current WAL position, once this request's writes committed.

    ``None`` when the position cannot prove anything: a non-PostgreSQL
    database, a transaction still open on ``default`` (its commit would land
    after the position), or any database error.
    """

    if not (_postgres("default") and _postgres("replica")):
        return None
    connection = connections["default"]
    if connection.in_atomic_block:
        return None
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_current_wal_lsn()::text")
            row = cursor.fetchone()
    except Exception:
        logger.warning("read-your-own-writes: primary WAL position unavailable", exc_info=True)
        return None
    value = str(row[0]).upper() if row and row[0] else ""
    return value if _LSN_RE.fullmatch(value) else None


def _replay_poll_rounds(wait_seconds: float) -> int:
    return max(1, math.ceil(wait_seconds / _REPLAY_POLL_SECONDS))


def replica_has_replayed(lsn: str, *, wait_seconds: float = 0) -> bool:
    """Whether the standby has replayed the primary up to ``lsn``.

    One query on the local standby; with ``wait_seconds`` that one query
    polls until replay catches up or the wait runs out.  A position this
    worker already verified (``_VERIFIED_REPLAY_LSN``) answers at once with
    no query: replay never moves backwards, so the earlier poll already
    proved it.  Any doubt (bad value, not a standby, error) answers
    ``False`` so the request stays on the primary.
    """

    if not _LSN_RE.fullmatch(lsn) or not _postgres("replica"):
        return False
    global _VERIFIED_REPLAY_LSN
    position = _parse_lsn(lsn)
    if (
        position is not None
        and _VERIFIED_REPLAY_LSN is not None
        and position <= _VERIFIED_REPLAY_LSN
    ):
        return True
    try:
        with connections["replica"].cursor() as cursor:
            if wait_seconds:
                # Poll inside one local standby round trip: check at once,
                # then every ``_REPLAY_POLL_SECONDS`` until replay reaches
                # ``lsn`` or ``wait_seconds`` ran out.  The sleep's argument
                # names the iteration so PostgreSQL re-runs the function scan
                # each round instead of reusing its first result.  Off a
                # standby the position is NULL, which ends the loop at once.
                cursor.execute(
                    "WITH RECURSIVE replay(n, ok) AS ("
                    "SELECT 0, pg_last_wal_replay_lsn() >= %s::pg_lsn "
                    "UNION ALL "
                    "SELECT replay.n + 1, (SELECT pg_last_wal_replay_lsn() >= %s::pg_lsn "
                    "FROM pg_sleep(%s::float8 + 0 * replay.n)) "
                    "FROM replay WHERE NOT replay.ok AND replay.n < %s"
                    ") SELECT COALESCE(bool_or(ok), FALSE) FROM replay",
                    [lsn, lsn, _REPLAY_POLL_SECONDS, _replay_poll_rounds(wait_seconds)],
                )
            else:
                cursor.execute("SELECT pg_last_wal_replay_lsn() >= %s::pg_lsn", [lsn])
            row = cursor.fetchone()
    except Exception:
        logger.warning("read-your-own-writes: standby replay position unavailable", exc_info=True)
        return False
    replayed = bool(row and row[0])
    if (
        replayed
        and position is not None
        and (_VERIFIED_REPLAY_LSN is None or position > _VERIFIED_REPLAY_LSN)
    ):
        _VERIFIED_REPLAY_LSN = position
    return replayed


#: How long a header write waits for the standby before giving up on it.
REPLICA_REPLAY_WAIT_SECONDS = 2.0


def wait_for_replica_replay(max_seconds: float = REPLICA_REPLAY_WAIT_SECONDS) -> bool:
    """Wait (bounded) until the standby shows every write committed so far.

    Returns ``True`` when a standby position was compared at all (PostgreSQL
    primary and standby, outside a transaction), whether or not it caught up
    in time, so a caller knows a second cache reset is worth doing.  Without
    a standby, or inside a transaction, it returns ``False`` at once.
    """

    lsn = primary_wal_lsn()
    if lsn is None:
        return False
    deadline = time.monotonic() + max_seconds
    while not replica_has_replayed(lsn) and time.monotonic() < deadline:
        time.sleep(0.05)
    return True


def _cookie_value(lsn: str | None) -> str:
    # ``/`` is not a plain cookie character; ``16/B374D848`` travels as
    # ``16-B374D848``.
    return lsn.replace("/", "-") if lsn else _PLAIN_PIN


#: The browser's highest WAL position this browser already saw replayed.
#: The pin cookie (``_dtc_rw``) lives 5 s; a burst of page views after one
#: write carries the same pin, and without this every one of them would pay
#: the standby replay poll.  The first request that verifies the pin stores
#: it here for a minute, and every later request carrying a pin at or below
#: it skips the poll: replay positions never move backwards on one standby,
#: so the verifying poll already proved the write visible.  A newer write
#: (a higher pin) still polls once, and a poll that answers False leaves
#: this alone (fail closed).  Intake 61a4d1af: about half of signed-in
#: ``/courses/<slug>`` renders arrive pinned, and the poll is the steady
#: fourth standby statement on them.
_VERIFIED_COOKIE = "_dtc_rwv"
_VERIFIED_COOKIE_MAX_AGE_SECONDS = 60


def _verified_lsn_from_request(request: HttpRequest) -> int | None:
    """The browser's highest verified WAL position, or ``None``."""

    raw = request.COOKIES.get(_VERIFIED_COOKIE)
    if not raw:
        return None
    return _parse_lsn(raw)


def _pin_lsn(request: HttpRequest) -> str | None:
    """The request's read-your-writes position, or ``None`` when there is none."""

    cookie = request.COOKIES.get(READ_YOUR_OWN_WRITES_COOKIE)
    if not cookie or cookie == _PLAIN_PIN:
        return None
    lsn = cookie.upper().replace("-", "/")
    return lsn if _LSN_RE.fullmatch(lsn) else None


def _pinned_to_primary(request: HttpRequest) -> bool:
    cookie = request.COOKIES.get(READ_YOUR_OWN_WRITES_COOKIE)
    if not cookie:
        return False
    if cookie == _PLAIN_PIN:
        return True
    lsn = _pin_lsn(request)
    if lsn is None:
        # Not a position at all: the standby check would reject it and the
        # request would stay on the primary, as before.
        return not replica_has_replayed(cookie.upper().replace("-", "/"))
    position = _parse_lsn(lsn)
    verified = _verified_lsn_from_request(request)
    if (
        position is not None
        and verified is not None
        and position <= verified
        and request.method in _SAFE_METHODS
        and settings.SESSION_COOKIE_NAME in request.COOKIES
    ):
        # This browser already saw the standby replay this far: no poll.
        return False
    if (
        request.method in _SAFE_METHODS
        and settings.SESSION_COOKIE_NAME in request.COOKIES
        and request.path_info.startswith("/courses/")
    ):
        try:
            match = resolve(request.path_info, getattr(request, "urlconf", None))
        except Resolver404:
            pass
        else:
            if match.view_name == "course_family":
                return not replica_has_replayed(
                    lsn, wait_seconds=_COURSE_FAMILY_REPLAY_GRACE_SECONDS
                )
    return not replica_has_replayed(lsn)


def _reads_replica_until_write(request: HttpRequest) -> bool:
    """Whether this unsafe request's route reads from the standby until it writes."""

    url_names = getattr(settings, "DB_REPLICA_UNTIL_WRITE_URL_NAMES", ())
    if not url_names:
        return False
    try:
        match = resolve(request.path_info, getattr(request, "urlconf", None))
    except Resolver404:
        return False
    # A repeat autosave already needs the primary for its conditional write.
    # Honor the browser's pin directly for the session read, avoiding a
    # standby replay probe on every edit. Unpinned saves still use the replica.
    if (
        match.view_name == "embedded_homework_answer"
        and request.method == "POST"
        and request.COOKIES.get(READ_YOUR_OWN_WRITES_COOKIE)
    ):
        return False
    # A namespaced entry (``onboarding:confirm``) matches only its own app's
    # route, so another app's ``confirm`` keeps reading the primary.
    return match.url_name in url_names or match.view_name in url_names


def _remember_verified_replay(request: HttpRequest, response: HttpResponse) -> None:
    """Store the pin this request verified as replayed, for the next ones.

    Called when the request read from the standby despite carrying a pin:
    either the standby poll just proved it replayed, or an earlier poll
    (this browser's verified cookie) already had.  The next request with a
    pin at or below it skips the poll.  Takes the higher of the pin and the
    stored mark so a newer verification is never clobbered by an older one.
    """

    lsn = _pin_lsn(request)
    if lsn is None:
        return
    position = _parse_lsn(lsn)
    if position is None:
        return
    verified = _verified_lsn_from_request(request)
    if verified is not None and verified > position:
        position = verified
    response.set_cookie(
        _VERIFIED_COOKIE,
        _cookie_value(f"{position >> 32:X}/{position & 0xFFFFFFFF:X}"),
        max_age=_VERIFIED_COOKIE_MAX_AGE_SECONDS,
        httponly=True,
        samesite="Lax",
        path="/",
        secure=request.is_secure(),
    )


class ReadReplicaMiddleware:
    """Enable replica reads for safe requests and pin clients that just wrote to primary."""

    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if "replica" not in settings.DATABASES:
            return self.get_response(request)

        is_safe = request.method in _SAFE_METHODS
        # Other unsafe requests read the primary anyway; only a request that
        # may read the standby pays for the standby check.
        replica_eligible = is_safe or _reads_replica_until_write(request)
        pinned: bool | None = None

        def route_to_replica() -> bool:
            nonlocal pinned
            pinned = replica_eligible and _pinned_to_primary(request)
            return replica_eligible and not pinned

        # A cached homepage can resolve the signed-in session and render
        # without SQL. Defer the poll until a read actually needs routing.
        use_replica = (
            SimpleLazyObject(route_to_replica)
            if is_safe and request.path_info == "/" and _pin_lsn(request) is not None
            else route_to_replica()
        )
        token_use = _use_replica.set(use_replica)
        token_wrote = _wrote_in_request.set(False)
        token_lsn = _committed_lsn.set(None)
        try:
            with connections["default"].execute_wrapper(_mark_writes):
                response = self.get_response(request)
            wrote = _wrote_in_request.get()
            committed_lsn = _committed_lsn.get()
        finally:
            _use_replica.reset(token_use)
            _wrote_in_request.reset(token_wrote)
            _committed_lsn.reset(token_lsn)

        # Pin only a client whose request actually wrote: an unsafe request
        # that changed nothing (a rejected form, a 400 from a JSON endpoint,
        # the OAuth start POST) has no write to read back, and pinning it
        # sent that visitor's next page views to the remote primary for 5 s
        # (intake fd400b73: a browser timezone the server rejects re-posted
        # on every page view and pinned each following navigation).
        # Relay callbacks have no browser session or read-after-write navigation.
        # Avoid a primary WAL lookup for a pin cookie Relay will never use.
        if wrote and request.path_info != "/internal/jobs/run":
            response.set_cookie(
                READ_YOUR_OWN_WRITES_COOKIE,
                _cookie_value(committed_lsn or primary_wal_lsn()),
                max_age=READ_YOUR_OWN_WRITES_PIN_SECONDS,
                httponly=True,
                samesite="Lax",
                path="/",
                secure=request.is_secure(),
            )
        elif pinned is False and replica_eligible:
            _remember_verified_replay(request, response)
        return response
