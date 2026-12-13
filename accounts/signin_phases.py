"""Per-phase timing for the sign-in routes (intake 9faef1b6).

The access log records one ``duration_ms`` per request.  For the password
login POST and the provider OAuth callbacks that single number mixes four
costs with different owners: the provider's HTTPS round trips (token
exchange, profile and address fetches), password hashing, SQL against the
primary database, and the session and post-login writes.  This middleware
splits a sign-in request into those phases and writes one structured log
line per request::

    signin_phases route=/accounts/google/login/callback/ method=GET status=302
      total_ms=... provider_ms=... provider_n=... hash_ms=... db_ms=... db_n=...
      replica_ms=... replica_n=... commit_ms=... commit_n=...
      session_db_ms=... session_db_n=... ratelimit_db_ms=... ratelimit_db_n=...
      signal_ms=... other_ms=...

``db_*`` covers every statement Django executed (all aliases); the
``session_db_*`` and ``ratelimit_db_*`` fields are the share of it spent on
``django_session``/``accounts_usersession`` and on the login rate limiter.
``hash_ms`` and ``provider_ms`` exclude any SQL issued inside them, and
``signal_ms`` is the wall time of this site's ``user_logged_in`` receiver
(its SQL included, so it overlaps ``db_ms``).  ``commit_ms`` times transaction
COMMITs, which execute wrappers do not see.  ``other_ms`` is the remainder:
Python, templates, waiting for the GIL or a CPU.

The course registration POST (``/courses/register/<slug>/``, intake
488a5ac3) is measured the same way and logged as ``registration_phases``:
its time is almost all sequential round trips to the primary database over
WireGuard, and ``replica_ms``/``replica_n`` (the share of ``db_*`` served by
the local standby) shows which reads no longer make that trip.  Two
app-phase splits narrow ``other_ms`` (intake 28d500c6): ``form_ms`` is the
member form's construction and validation, ``save_ms`` the registration
write itself.  Both exclude the SQL they trigger (like ``hash_ms``), so
they are a breakdown of ``other_ms``, not an addition to it.  ``slow_ms``
and ``slow_fp`` name the three slowest statements and their fingerprints
(``operation.table``, fingerprint only, never a parameter or literal), so
the p95 tail attributes to a statement, a COMMIT or the app.

Only the URL template, method, status and timings are logged -- never a
path, query string, code, token, address or user id.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from django.db import connections
from django.http import HttpRequest, HttpResponse

logger = logging.getLogger(__name__)

_CALLBACK_PATH = re.compile(r"/accounts/[a-z0-9_-]{1,32}/login/callback/")
_LOGIN_PATH = "/accounts/login/"
_REGISTRATION_POST_PATH = re.compile(r"/courses/register/[-a-zA-Z0-9_]{1,100}/")
_SESSION_TABLES = ("django_session", "accounts_usersession")
_RATELIMIT_TABLES = ("management_auth_apirate",)

#: Statements worth tracking individually in the tail attribution.  Anything
#: else (SAVEPOINT/RELEASE chatter, ``BEGIN``) still counts into ``db_ms``
#: but is fingerprinted as its operation alone.
_SLOW_OPERATIONS = frozenset({"select", "insert", "update", "delete", "with", "explain", "commit"})

_OPERATION_RE = re.compile(r"^\W*([A-Za-z]+)")
_TABLE_RE = re.compile(
    r'\b(?:from|into|update)\s+"?([A-Za-z_][\w]*)"?(?:\."?([A-Za-z_][\w]*)"?)?',
    re.IGNORECASE,
)
_UNSAFE_FINGERPRINT_RE = re.compile(r"[^a-z0-9_.]")


def _fingerprint(sql: str | None) -> str:
    """The statement's shape, never its data: ``operation.table``.

    Only the leading keyword and the first table after ``FROM``/``INTO``/
    ``UPDATE`` are kept, lowercased to ``[a-z0-9_.]``.  Parameters, literals,
    email addresses and ``WHERE`` clauses never reach the log line.
    """

    if not isinstance(sql, str) or not sql:
        return "other"
    operation_match = _OPERATION_RE.match(sql)
    operation = operation_match.group(1).lower() if operation_match is not None else "other"
    if operation not in _SLOW_OPERATIONS:
        operation = "other"
    table = ""
    match = _TABLE_RE.search(sql)
    if match is not None:
        table = (match.group(2) or match.group(1) or "").lower()[:40]
    fingerprint = f"{operation}.{table}" if table else operation
    return _UNSAFE_FINGERPRINT_RE.sub("", fingerprint) or "other"


@dataclass
class SignInPhases:
    started: float
    totals: dict[str, float] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    #: Every measured statement's ``(elapsed_ms, fingerprint)``; the log line
    #: keeps only the three slowest (intake 28d500c6).
    slow: list[tuple[float, str]] = field(default_factory=list)

    def add(self, phase: str, elapsed_ms: float) -> None:
        self.totals[phase] = self.totals.get(phase, 0.0) + elapsed_ms
        self.counts[phase] = self.counts.get(phase, 0) + 1


_current: ContextVar[SignInPhases | None] = ContextVar("signin_phases", default=None)


def is_signin_request(request: HttpRequest) -> bool:
    path = request.path_info
    if request.method == "POST" and path == _LOGIN_PATH:
        return True
    return request.method == "GET" and _CALLBACK_PATH.fullmatch(path) is not None


def is_registration_post(request: HttpRequest) -> bool:
    return (
        request.method == "POST"
        and _REGISTRATION_POST_PATH.fullmatch(request.path_info) is not None
    )


def measured_label(request: HttpRequest) -> str | None:
    """The log label for a measured request, ``None`` for every other request."""

    if is_signin_request(request):
        return "signin_phases"
    if is_registration_post(request):
        return "registration_phases"
    return None


@contextmanager
def timed(phase: str, *, exclusive: bool = True) -> Iterator[None]:
    """Time a block as ``phase`` when a sign-in request is being measured.

    ``exclusive`` subtracts SQL and provider time spent inside the block, so a
    password check that rehashes and saves the user is not counted twice.
    """

    phases = _current.get()
    if phases is None:
        yield
        return
    nested_before = phases.totals.get("db", 0.0) + phases.totals.get("provider", 0.0)
    start = time.perf_counter()
    try:
        yield
    finally:
        elapsed = (time.perf_counter() - start) * 1000
        if exclusive:
            nested_after = phases.totals.get("db", 0.0) + phases.totals.get("provider", 0.0)
            elapsed -= nested_after - nested_before
        phases.add(phase, max(elapsed, 0.0))


def _db_wrapper(
    execute: Callable[..., Any],
    sql: str,
    params: Any,
    many: bool,
    context: dict[str, Any],
) -> Any:
    phases = _current.get()
    if phases is None:
        return execute(sql, params, many, context)
    start = time.perf_counter()
    try:
        return execute(sql, params, many, context)
    finally:
        elapsed = (time.perf_counter() - start) * 1000
        phases.add("db", elapsed)
        if len(phases.slow) < 64:
            phases.slow.append((elapsed, _fingerprint(sql)))
        connection = context.get("connection")
        if connection is not None and connection.alias != "default":
            phases.add("replica", elapsed)
        lowered = sql.lower() if isinstance(sql, str) else ""
        if any(table in lowered for table in _SESSION_TABLES):
            phases.add("session_db", elapsed)
        elif any(table in lowered for table in _RATELIMIT_TABLES):
            phases.add("ratelimit_db", elapsed)


@contextmanager
def _timed_commits(connection: Any) -> Iterator[None]:
    """Time this thread's COMMITs on ``connection`` while a request is measured."""

    original = connection.commit

    def commit() -> None:
        phases = _current.get()
        start = time.perf_counter()
        try:
            original()
        finally:
            if phases is not None:
                phases.add("commit", (time.perf_counter() - start) * 1000)

    connection.commit = commit
    try:
        yield
    finally:
        if connection.__dict__.get("commit") is commit:
            del connection.commit


def _format(phases: SignInPhases, total_ms: float) -> str:
    totals, counts = phases.totals, phases.counts
    accounted = (
        totals.get("db", 0.0)
        + totals.get("commit", 0.0)
        + totals.get("provider", 0.0)
        + totals.get("hash", 0.0)
    )
    parts = [f"total_ms={total_ms:.1f}"]
    for phase in (
        "provider",
        "hash",
        "db",
        "replica",
        "commit",
        "session_db",
        "ratelimit_db",
        "form",
        "save",
    ):
        parts.append(f"{phase}_ms={totals.get(phase, 0.0):.1f}")
        parts.append(f"{phase}_n={counts.get(phase, 0)}")
    parts.append(f"signal_ms={totals.get('signal', 0.0):.1f}")
    parts.append(f"other_ms={max(total_ms - accounted, 0.0):.1f}")
    slowest = sorted(phases.slow, key=lambda item: item[0], reverse=True)[:3]
    parts.append(f"slow_ms={','.join(f'{elapsed:.1f}' for elapsed, _ in slowest)}")
    parts.append(f"slow_fp={'|'.join(fingerprint for _, fingerprint in slowest)}")
    return " ".join(parts)


class SignInPhaseMiddleware:
    """Measure and log the phases of a sign-in or course registration request."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        label = measured_label(request)
        if label is None:
            return self.get_response(request)
        phases = SignInPhases(started=time.perf_counter())
        token = _current.set(phases)
        status = "error"
        try:
            with ExitStack() as stack:
                for alias in connections:
                    stack.enter_context(connections[alias].execute_wrapper(_db_wrapper))
                    stack.enter_context(_timed_commits(connections[alias]))
                response = self.get_response(request)
            status = str(response.status_code)
            return response
        finally:
            _current.reset(token)
            total_ms = (time.perf_counter() - phases.started) * 1000
            try:
                match = getattr(request, "resolver_match", None)
                route = "/" + match.route.lstrip("/") if match is not None else "unmatched"
                logger.info(
                    "%s route=%s method=%s status=%s %s",
                    label,
                    route,
                    request.method,
                    status,
                    _format(phases, total_ms),
                )
            except Exception:  # Timing must never fail a sign-in.
                logger.debug("signin_phases logging failed", exc_info=True)
