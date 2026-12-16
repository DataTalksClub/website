"""Per-request phase timing for the gunicorn access log (intake bc7fe144).

``duration_ms`` in the access log is one wall-clock number measured from the
moment a gunicorn thread starts the request.  It cannot say whether a slow
request waited for a thread, waited for the GIL behind another thread in the
same process, ran Python, or waited on Postgres or Redis.  This module splits
every request into those phases and hands them to the access log through
WSGI environ keys (``%({dtc.<name>}e)s`` atoms, see ``core.source_policy``):

``queue_ms``  time from the gthread worker queueing the ready connection to a
              thread picking it up (wait for a free worker thread; requests
              waiting in this queue are invisible in ``duration_ms``).
``inflight``  requests already running in this worker process when this one
              started (threads competing for the same GIL).
``app_ms``    wall time inside Django (outermost middleware).
``cpu_ms``    CPU time of this request's thread (``time.thread_time``):
              Python render plus driver work, excluding any wait.
``db_n``/``db_ms``    SQL statements and their wall time, all aliases.
``dbp_n``/``dbp_ms``  the share on the primary (``default``) alias, which is
              timed separately from the replica.
``db_steps``   confirmation and draft POSTs, homework and Google callback GETs.
              Up to 24 fixed labels
              and wall times in ms. p/r denotes primary/other. SQL execution
              includes autocommit. Explicit commits and new connections are
              separate. No query text or parameters enter the log.
``cache_n``/``cache_ms`` Redis round trips (cache, page cache, shared TTL
              cache) and their wall time.
``render_ms``  wall time inside the outermost Django template render (any
              SQL or Redis a template triggers is inside it and also in
              ``db_ms``/``cache_ms``; intake 8fe34533).
``ext_n``/``ext_ms``  outbound HTTP calls made on the request thread
              (``requests``/``boto3`` via urllib3, ``urllib.request``,
              ``http.client``, ``httpx``) and their wall time; a retried or
              redirected call counts once.
``spc_hit``/``spc_miss``  shared public values (``core.shared_public_cache``)
              served from the shared cache / built because absent (intake
              949f18e6).
``spc_bytes``  bytes Redis returned for those shared-value reads (the
              serialized size this request unpickled; 0 off Redis).
``view_ms``    wall time inside the view function itself (middleware and a
              lazily rendered ``TemplateResponse`` excluded).
``pre_cpu_ms``/``view_cpu_ms``  request-thread CPU before the first synchronous
              view and inside synchronous views on db_steps routes. Subtract
              both from cpu_ms for response work (allow rounding). A dash
              means no timed view ran or the route was not sampled.
``gc_ms``/``gc2_n``   time this process spent in the cyclic garbage collector
              while the request ran (any thread: a collection holds the GIL,
              so it stalls every thread) and the number of full (generation
              2) collections among them.

``app_ms - cpu_ms - db_ms - cache_ms`` is time the thread was runnable but not
running (GIL or host CPU contention) plus any other I/O.  Only numbers are
logged; no path, query, header or user data.
"""

from __future__ import annotations

import asyncio
import functools
import gc
import importlib
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from typing import Any

from django.db import connections
from django.http import HttpRequest, HttpResponse

QUEUE_MS_KEY = "dtc.queue_ms"
INFLIGHT_KEY = "dtc.inflight"
APP_MS_KEY = "dtc.app_ms"
CPU_MS_KEY = "dtc.cpu_ms"
DB_N_KEY = "dtc.db_n"
DB_MS_KEY = "dtc.db_ms"
DBP_N_KEY = "dtc.dbp_n"
DBP_MS_KEY = "dtc.dbp_ms"
CACHE_N_KEY = "dtc.cache_n"
CACHE_MS_KEY = "dtc.cache_ms"
RENDER_MS_KEY = "dtc.render_ms"
EXT_N_KEY = "dtc.ext_n"
EXT_MS_KEY = "dtc.ext_ms"
SPC_HIT_KEY = "dtc.spc_hit"
SPC_MISS_KEY = "dtc.spc_miss"
SPC_BYTES_KEY = "dtc.spc_bytes"
VIEW_MS_KEY = "dtc.view_ms"
GC_MS_KEY = "dtc.gc_ms"
GC2_N_KEY = "dtc.gc2_n"

PRIMARY_ALIAS = "default"


class _Phases:
    __slots__ = (
        "cache_ms",
        "cache_n",
        "db_ms",
        "db_n",
        "dbp_ms",
        "dbp_n",
        "db_steps",
        "ext_depth",
        "ext_ms",
        "ext_n",
        "render_depth",
        "render_ms",
        "spc_bytes",
        "spc_hit",
        "spc_miss",
        "spc_reading",
        "view_cpu_start",
        "view_cpu_ms",
        "view_ms",
    )

    def __init__(self) -> None:
        self.db_steps: list[str] | None = None
        self.db_n = 0
        self.db_ms = 0.0
        self.dbp_n = 0
        self.dbp_ms = 0.0
        self.cache_n = 0
        self.cache_ms = 0.0
        self.render_depth = 0
        self.render_ms = 0.0
        self.ext_depth = 0
        self.ext_n = 0
        self.ext_ms = 0.0
        self.spc_hit = 0
        self.spc_miss = 0
        self.spc_bytes = 0
        self.spc_reading = False
        self.view_cpu_start: float | None = None
        self.view_cpu_ms = 0.0
        self.view_ms = 0.0


_current: ContextVar[_Phases | None] = ContextVar("dtc_request_phases", default=None)

# Set by the gthread hooks in ``gunicorn.conf.py`` on the thread that handles
# the connection; read here on the same thread.
_thread_state = threading.local()
_inflight_lock = threading.Lock()
_inflight = 0

# Process-wide garbage-collector totals, advanced by ``_gc_callback``.
_gc_state = {"started": 0.0, "total_ms": 0.0, "full_n": 0}


def _gc_callback(phase: str, info: dict[str, Any]) -> None:
    if phase == "start":
        _gc_state["started"] = time.perf_counter()
        return
    started = _gc_state["started"]
    if started:
        _gc_state["total_ms"] += (time.perf_counter() - started) * 1000
        _gc_state["started"] = 0.0
    if info.get("generation") == 2:
        _gc_state["full_n"] += 1


def install_gc_timing() -> None:
    """Accumulate collector pause time for the access log.  Idempotent."""

    if _gc_callback not in gc.callbacks:
        gc.callbacks.append(_gc_callback)


def mark_dequeued(queued_at: float | None) -> None:
    """Record how long the connection waited for a worker thread."""

    if queued_at is None:
        _thread_state.queue_ms = None
        return
    _thread_state.queue_ms = (time.perf_counter() - queued_at) * 1000


def _take_queue_ms() -> float | None:
    value = getattr(_thread_state, "queue_ms", None)
    _thread_state.queue_ms = None
    return value


def _sql_step(sql: Any) -> str:
    """Fixed labels only. Never log query text, identifiers or parameters."""
    if not isinstance(sql, str):
        return "other"
    text = sql.lower()
    verb = text.lstrip().split(None, 1)[0] if text.strip() else ""
    if verb not in {"select", "update", "insert", "delete", "with", "savepoint", "release"}:
        verb = "other"
    for table, label in (
        ("locked_intent as", "locked-intent"),
        ("lp_row as", "profile"),
        ('s_row as (insert into "socialaccount_socialaccount"', "signup"),
        ("cb_homework_steps_homeworkdraft", "draft"),
        ("django_session", "session"),
        ("onboarding_pendingintent", "intent"),
        ("accounts_loginidentity", "identity"),
        ("courses_courseregistration", "registration"),
        ("accounts_user", "user"),
        ("courses_enrollment", "enrollment"),
        ("courses_homework", "homework"),
        ("pg_current_wal_lsn(", "wal"),
        ("core_operationalsetting", "settings"),
        ("cb_config_setting", "config"),
        ("core_mailtemplatepublication", "mail-template"),
        ("surveys_surveyresponse", "survey"),
        ("socialaccount_socialaccount", "social"),
        ("account_emailaddress", "address"),
        ("courses_learnerprofile", "profile"),
        ("events_event", "event"),
        ("cb_jobs_jobintent", "job"),
        ("auth_user", "user"),
    ):
        if table in text:
            return f"{verb}-{label}"
    return verb


@contextmanager
def _connection_steps(connection: Any, steps: list[str], method: str) -> Iterator[None]:
    """Wrap only this request's thread-local connection, preserving outer wrappers."""
    original = getattr(connection, method)
    previous = vars(connection).get(method)
    prefix = "p" if connection.alias == PRIMARY_ALIAS else "r"

    def timed(*args: Any, **kwargs: Any) -> Any:
        start = time.perf_counter()
        try:
            return original(*args, **kwargs)
        finally:
            if len(steps) < 24:
                steps.append(f"{prefix}-{method}:{_fmt((time.perf_counter() - start) * 1000)}")

    setattr(connection, method, timed)
    try:
        yield
    finally:
        if vars(connection).get(method) is timed:
            if previous is None:
                delattr(connection, method)
            else:
                setattr(connection, method, previous)


def _db_wrapper(alias: str) -> Callable[..., Any]:
    def wrapper(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: Any
    ) -> Any:
        phases = _current.get()
        if phases is None:
            return execute(sql, params, many, context)
        started = time.perf_counter()
        try:
            return execute(sql, params, many, context)
        finally:
            elapsed = (time.perf_counter() - started) * 1000
            if phases.db_steps is not None and len(phases.db_steps) < 24:
                prefix = "p" if alias == PRIMARY_ALIAS else "r"
                phases.db_steps.append(f"{prefix}-{_sql_step(sql)}:{_fmt(elapsed)}")
            phases.db_n += 1
            phases.db_ms += elapsed
            if alias == PRIMARY_ALIAS:
                phases.dbp_n += 1
                phases.dbp_ms += elapsed

    return wrapper


def _response_bytes(response: Any) -> int:
    """Bytes in one Redis reply: a bulk string or an array of them (``MGET``)."""

    if isinstance(response, (bytes, bytearray, memoryview)):
        return len(response)
    if isinstance(response, (list, tuple)):
        return sum(len(item) for item in response if isinstance(item, (bytes, bytearray)))
    return 0


def _timed_redis(method: Callable[..., Any], *, counts: bool) -> Callable[..., Any]:
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        phases = _current.get()
        if phases is None:
            return method(self, *args, **kwargs)
        started = time.perf_counter()
        response = None
        try:
            response = method(self, *args, **kwargs)
            return response
        finally:
            phases.cache_ms += (time.perf_counter() - started) * 1000
            if counts:
                phases.cache_n += 1
                if phases.spc_reading:
                    phases.spc_bytes += _response_bytes(response)

    wrapper.__dtc_request_phases__ = True  # type: ignore[attr-defined]
    wrapper.__wrapped__ = method  # type: ignore[attr-defined]
    return wrapper


def install_redis_timing() -> bool:
    """Time every Redis send/receive while a request is being measured.

    One round trip is one ``read_response``; ``send_packed_command`` time is
    added to the wall time but not counted.  Idempotent.
    """

    try:
        from redis.connection import AbstractConnection
    except Exception:  # redis not installed (tests without the extra)
        return False
    if getattr(AbstractConnection.read_response, "__dtc_request_phases__", False):
        return True
    AbstractConnection.send_packed_command = _timed_redis(  # type: ignore[method-assign]
        AbstractConnection.send_packed_command, counts=False
    )
    AbstractConnection.read_response = _timed_redis(  # type: ignore[method-assign]
        AbstractConnection.read_response, counts=True
    )
    return True


def _timed_outermost(method: Callable[..., Any], *, kind: str) -> Callable[..., Any]:
    """Time ``method`` once per outermost call (``kind`` is render or ext).

    Templates nest (include, inclusion tags) and HTTP clients stack
    (requests -> urllib3 -> http.client, retries re-enter ``urlopen``), so
    only the outermost call on the request adds to the phase.
    """

    depth_attr = f"{kind}_depth"
    ms_attr = f"{kind}_ms"

    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        phases = _current.get()
        if phases is None:
            return method(self, *args, **kwargs)
        depth = getattr(phases, depth_attr)
        setattr(phases, depth_attr, depth + 1)
        started = time.perf_counter()
        try:
            return method(self, *args, **kwargs)
        finally:
            setattr(phases, depth_attr, depth)
            if depth == 0:
                setattr(
                    phases,
                    ms_attr,
                    getattr(phases, ms_attr) + (time.perf_counter() - started) * 1000,
                )
                if kind == "ext":
                    phases.ext_n += 1

    wrapper.__dtc_request_phases__ = True  # type: ignore[attr-defined]
    wrapper.__wrapped__ = method  # type: ignore[attr-defined]
    return wrapper


def _wrap_method(owner: Any, name: str, *, kind: str) -> None:
    method = getattr(owner, name, None)
    if method is None or getattr(method, "__dtc_request_phases__", False):
        return
    setattr(owner, name, _timed_outermost(method, kind=kind))


@contextmanager
def outside_calls(count: int) -> Iterator[None]:
    """Count ``count`` outbound calls made on other threads as this block's wall time.

    The HTTP client wrappers time calls on the request thread only (worker
    threads carry no measurement context).  A view that runs its calls on a
    pool and waits for them (the GitHub sign-in callback's ``/user`` and
    ``/user/emails``, intake 3ce11420) wraps the wait in this, so ``ext_ms``
    holds the time the request spent waiting on them.  Calls made on the
    request thread inside the block are not counted twice.
    """

    phases = _current.get()
    if phases is None:
        yield
        return
    depth = phases.ext_depth
    phases.ext_depth = depth + 1
    started = time.perf_counter()
    try:
        yield
    finally:
        phases.ext_depth = depth
        if depth == 0:
            phases.ext_ms += (time.perf_counter() - started) * 1000
            phases.ext_n += count


def note_shared_value(*, hit: bool) -> None:
    """Count one shared public value served (``hit``) or built for this request."""

    phases = _current.get()
    if phases is None:
        return
    if hit:
        phases.spc_hit += 1
    else:
        phases.spc_miss += 1


@contextmanager
def shared_read() -> Iterator[None]:
    """Attribute the Redis replies read inside the block to ``spc_bytes``."""

    phases = _current.get()
    if phases is None:
        yield
        return
    previous = phases.spc_reading
    phases.spc_reading = True
    try:
        yield
    finally:
        phases.spc_reading = previous


def _timed_view(view: Callable[..., Any]) -> Callable[..., Any]:
    if asyncio.iscoroutinefunction(view) or getattr(view, "__dtc_request_phases__", False):
        return view

    @functools.wraps(view)
    def timed(*args: Any, **kwargs: Any) -> Any:
        phases = _current.get()
        if phases is None:
            return view(*args, **kwargs)
        cpu_start = time.thread_time() if phases.db_steps is not None else None
        if phases.view_cpu_start is None:
            phases.view_cpu_start = cpu_start
        started = time.perf_counter()
        try:
            return view(*args, **kwargs)
        finally:
            phases.view_ms += (time.perf_counter() - started) * 1000
            if cpu_start is not None:
                phases.view_cpu_ms += (time.thread_time() - cpu_start) * 1000

    timed.__dtc_request_phases__ = True  # type: ignore[attr-defined]
    return timed


def install_view_timing() -> None:
    """Time the view callable of every measured request.  Idempotent.

    Django wraps each resolved view in ``BaseHandler.make_view_atomic`` right
    before calling it; timing the wrapped callable there sees exactly the
    view's own run.
    """

    from django.core.handlers.base import BaseHandler

    original = BaseHandler.make_view_atomic
    if getattr(original, "__dtc_request_phases__", False):
        return

    def make_view_atomic(self: Any, view: Callable[..., Any]) -> Callable[..., Any]:
        return _timed_view(original(self, view))

    make_view_atomic.__dtc_request_phases__ = True  # type: ignore[attr-defined]
    make_view_atomic.__wrapped__ = original  # type: ignore[attr-defined]
    BaseHandler.make_view_atomic = make_view_atomic  # type: ignore[method-assign]


def install_render_timing() -> None:
    """Time Django template renders while a request is measured.  Idempotent."""

    from django.template.base import Template

    _wrap_method(Template, "render", kind="render")


def install_outside_call_timing() -> None:
    """Time outbound HTTP calls while a request is measured.  Idempotent."""

    import http.client
    import urllib.request

    _wrap_method(http.client.HTTPConnection, "getresponse", kind="ext")
    _wrap_method(urllib.request.OpenerDirector, "open", kind="ext")
    try:
        from urllib3.connectionpool import HTTPConnectionPool
    except Exception:
        pass
    else:
        _wrap_method(HTTPConnectionPool, "urlopen", kind="ext")
    try:
        # Optional dependency (the Relay/Slack helpers import it lazily).
        httpx = importlib.import_module("httpx")
    except Exception:
        pass
    else:
        _wrap_method(httpx.Client, "send", kind="ext")


def _fmt(value: float) -> str:
    return str(int(round(value)))


class RequestPhaseMiddleware:
    """Measure the phases of every request for the access log."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response
        install_redis_timing()
        install_gc_timing()
        install_render_timing()
        install_outside_call_timing()
        install_view_timing()

    def __call__(self, request: HttpRequest) -> HttpResponse:
        global _inflight
        queue_ms = _take_queue_ms()
        with _inflight_lock:
            inflight = _inflight
            _inflight += 1
        phases = _Phases()
        path = request.path_info.rstrip("/")
        if (
            request.method == "POST"
            and path.startswith(("/onboarding/confirm/", "/api/homework-drafts/"))
        ) or (
            request.method == "GET"
            and (
                path == "/accounts/google/login/callback"
                or (path.startswith("/courses/") and path.endswith("/homework"))
            )
        ):
            phases.db_steps = []
        token = _current.set(phases)
        started = time.perf_counter()
        cpu_started = time.thread_time()
        gc_ms_started = _gc_state["total_ms"]
        gc_full_started = _gc_state["full_n"]
        try:
            with ExitStack() as stack:
                for alias in connections:
                    conn = connections[alias]
                    if phases.db_steps is not None:
                        for method in ("connect", "commit"):
                            stack.enter_context(_connection_steps(conn, phases.db_steps, method))
                    stack.enter_context(conn.execute_wrapper(_db_wrapper(alias)))
                return self.get_response(request)
        finally:
            app_ms = (time.perf_counter() - started) * 1000
            cpu_ms = (time.thread_time() - cpu_started) * 1000
            _current.reset(token)
            with _inflight_lock:
                _inflight -= 1
            meta = request.META
            meta[QUEUE_MS_KEY] = "-" if queue_ms is None else _fmt(queue_ms)
            meta[INFLIGHT_KEY] = str(inflight)
            meta[APP_MS_KEY] = _fmt(app_ms)
            meta[CPU_MS_KEY] = _fmt(cpu_ms)
            if phases.view_cpu_start is not None:
                meta["dtc.pre_cpu_ms"] = _fmt((phases.view_cpu_start - cpu_started) * 1000)
                meta["dtc.view_cpu_ms"] = _fmt(phases.view_cpu_ms)
            else:
                meta["dtc.pre_cpu_ms"] = meta["dtc.view_cpu_ms"] = "-"
            meta["dtc.db_steps"] = ",".join(phases.db_steps or ()) or "-"
            meta[DB_N_KEY] = str(phases.db_n)
            meta[DB_MS_KEY] = _fmt(phases.db_ms)
            meta[DBP_N_KEY] = str(phases.dbp_n)
            meta[DBP_MS_KEY] = _fmt(phases.dbp_ms)
            meta[CACHE_N_KEY] = str(phases.cache_n)
            meta[CACHE_MS_KEY] = _fmt(phases.cache_ms)
            meta[RENDER_MS_KEY] = _fmt(phases.render_ms)
            meta[EXT_N_KEY] = str(phases.ext_n)
            meta[EXT_MS_KEY] = _fmt(phases.ext_ms)
            meta[SPC_HIT_KEY] = str(phases.spc_hit)
            meta[SPC_MISS_KEY] = str(phases.spc_miss)
            meta[SPC_BYTES_KEY] = str(phases.spc_bytes)
            meta[VIEW_MS_KEY] = _fmt(phases.view_ms)
            meta[GC_MS_KEY] = _fmt(_gc_state["total_ms"] - gc_ms_started)
            meta[GC2_N_KEY] = str(int(_gc_state["full_n"] - gc_full_started))


def install_gthread_queue_timing(worker: Any) -> bool:
    """Stamp when a gthread worker queues a ready connection for its pool.

    ``enqueue_req`` runs on the worker's main loop when a connection becomes
    readable; ``handle`` runs on the pool thread that serves it.  The gap is
    the wait for a free thread.  Other worker classes are left untouched.
    """

    enqueue = getattr(worker, "enqueue_req", None)
    handle = getattr(worker, "handle", None)
    if enqueue is None or handle is None or getattr(worker, "_dtc_queue_timing", False):
        return False

    def enqueue_req(conn: Any) -> Any:
        try:
            conn._dtc_queued_at = time.perf_counter()
        except Exception:
            pass
        return enqueue(conn)

    def timed_handle(conn: Any) -> Any:
        mark_dequeued(getattr(conn, "_dtc_queued_at", None))
        return handle(conn)

    worker.enqueue_req = enqueue_req
    worker.handle = timed_handle
    worker._dtc_queue_timing = True
    return True
