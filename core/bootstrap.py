"""Typed, fail-closed parsing for settings needed before Django can start."""

from __future__ import annotations

import re
from collections.abc import Collection
from enum import StrEnum
from pathlib import Path
from typing import Any, NoReturn, cast

import dj_database_url
from django.core.exceptions import ImproperlyConfigured

MAX_BOOTSTRAP_VALUE_LENGTH = 4096
MAX_BOOTSTRAP_LIST_ITEMS = 128
MAX_BOOTSTRAP_LIST_ITEM_LENGTH = 512
_INTEGER_PATTERN = re.compile(r"-?(?:0|[1-9][0-9]*)")
_MISSING = object()


class RuntimeEnvironment(StrEnum):
    """The environments with distinct bootstrap safety behavior."""

    LOCAL = "local"
    TEST = "test"
    DEVELOPMENT = "development"
    PRODUCTION = "production"


class BootstrapConfigurationError(ImproperlyConfigured):
    """A configuration error whose text never contains the rejected value."""


def _fail(name: str, reason: str) -> NoReturn:
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
        name = "BOOTSTRAP_SETTING"
    if not re.fullmatch(r"[a-z0-9-]+", reason):
        reason = "invalid-value"
    raise BootstrapConfigurationError(f"Invalid bootstrap setting {name}: {reason}") from None


def _text(name: str, value: object, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        _fail(name, "expected-string")
    if len(value) > MAX_BOOTSTRAP_VALUE_LENGTH:
        _fail(name, "value-too-long")
    if not allow_empty and not value:
        _fail(name, "missing")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        _fail(name, "control-character")
    return value


def parse_bool(name: str, value: object, *, default: bool | object = _MISSING) -> bool:
    """Parse only canonical lower-case or numeric boolean literals."""

    if value is None:
        if default is _MISSING:
            _fail(name, "missing")
        if not isinstance(default, bool):
            _fail(name, "invalid-default")
        return default
    text = _text(name, value)
    if text in {"true", "1"}:
        return True
    if text in {"false", "0"}:
        return False
    _fail(name, "expected-boolean")


def parse_int(
    name: str,
    value: object,
    *,
    default: int | object = _MISSING,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    """Parse a canonical base-ten integer and enforce optional inclusive bounds."""

    if value is None:
        if default is _MISSING:
            _fail(name, "missing")
        if isinstance(default, bool) or not isinstance(default, int):
            _fail(name, "invalid-default")
        result = default
    else:
        text = _text(name, value)
        if not _INTEGER_PATTERN.fullmatch(text):
            _fail(name, "expected-integer")
        try:
            result = int(text, 10)
        except ValueError:
            _fail(name, "expected-integer")
    if minimum is not None and result < minimum:
        _fail(name, "below-minimum")
    if maximum is not None and result > maximum:
        _fail(name, "above-maximum")
    return result


def parse_list(
    name: str,
    value: object,
    *,
    default: tuple[str, ...] = (),
    separator: str = ",",
    required: bool = False,
    unique: bool = True,
    maximum_items: int = MAX_BOOTSTRAP_LIST_ITEMS,
    maximum_item_length: int = MAX_BOOTSTRAP_LIST_ITEM_LENGTH,
) -> tuple[str, ...]:
    """Parse a bounded separator-delimited list without silently dropping empty items."""

    if len(separator) != 1 or separator.isspace():
        _fail(name, "invalid-separator")
    if maximum_items < 1 or maximum_item_length < 1:
        _fail(name, "invalid-bounds")
    if value is None:
        items = tuple(default)
    else:
        text = _text(name, value, allow_empty=True)
        if not text:
            items = ()
        else:
            split = text.split(separator)
            if any(not item.strip() for item in split):
                _fail(name, "empty-list-item")
            items = tuple(item.strip() for item in split)
    if required and not items:
        _fail(name, "missing")
    if len(items) > maximum_items:
        _fail(name, "too-many-items")
    for item in items:
        _text(name, item)
        if len(item) > maximum_item_length:
            _fail(name, "list-item-too-long")
    if unique and len(set(items)) != len(items):
        _fail(name, "duplicate-list-item")
    return items


def parse_environment(
    value: object,
    *,
    name: str = "DTC_ENVIRONMENT",
    default: RuntimeEnvironment = RuntimeEnvironment.LOCAL,
) -> RuntimeEnvironment:
    """Parse the exact runtime environment name used by bootstrap policy."""

    if value is None:
        return default
    text = _text(name, value)
    try:
        return RuntimeEnvironment(text)
    except ValueError:
        _fail(name, "unknown-environment")


def require_environment(
    actual: RuntimeEnvironment,
    expected: RuntimeEnvironment,
    *,
    name: str = "DTC_ENVIRONMENT",
) -> None:
    """Fail when a deployed settings module is paired with another environment."""

    if actual is not expected:
        _fail(name, "environment-mismatch")


def parse_secret(
    name: str,
    value: object,
    *,
    forbidden_values: Collection[str] = (),
    minimum_length: int = 50,
    minimum_unique_characters: int = 5,
) -> str:
    """Validate a bootstrap secret without ever including it in an error."""

    text = _text(name, value)
    stripped = text.strip()
    if not stripped:
        _fail(name, "missing")
    if minimum_length < 1 or minimum_unique_characters < 1:
        _fail(name, "invalid-bounds")
    if (
        text != stripped
        or stripped in forbidden_values
        or stripped.startswith("django-insecure-")
        or len(text) < minimum_length
        or len(set(text)) < minimum_unique_characters
    ):
        _fail(name, "unsafe-secret")
    return text


def parse_database_url(
    name: str,
    value: object,
    *,
    environment: RuntimeEnvironment,
    allow_sqlite: bool = False,
    conn_max_age: int | None = None,
    conn_health_checks: bool = False,
) -> dict[str, Any]:
    """Parse a database URL and require PostgreSQL for deployed environments.

    The rejected URL is deliberately omitted from all errors because it can contain a
    username and password.
    """

    text = _text(name, value)
    if any(character.isspace() for character in text):
        _fail(name, "invalid-database-url")
    try:
        database = cast(
            dict[str, Any],
            dj_database_url.parse(
                text,
                conn_max_age=conn_max_age,
                conn_health_checks=conn_health_checks,
            ),
        )
    except Exception:  # dj-database-url may wrap backend-specific parser errors.
        _fail(name, "invalid-database-url")
    engine = database.get("ENGINE")
    if not isinstance(engine, str) or not engine:
        _fail(name, "invalid-database-url")
    if (
        environment
        in {
            RuntimeEnvironment.DEVELOPMENT,
            RuntimeEnvironment.PRODUCTION,
        }
        and engine != "django.db.backends.postgresql"
    ):
        _fail(name, "deployed-requires-postgresql")
    if engine == "django.db.backends.sqlite3" and not allow_sqlite:
        _fail(name, "sqlite-not-allowed")
    return database


#: ``DATABASE_POOL_MODE`` values: empty for a direct connection, or
#: ``transaction`` for PgBouncer in transaction pooling mode.
POOL_MODE_TRANSACTION = "transaction"
POOL_MODES = ("", POOL_MODE_TRANSACTION)
#: Seconds a pooled client connection (Django -> local PgBouncer) is reused.
POOLED_CONN_MAX_AGE = 600
#: PgBouncer database alias suffix for the session-mode pool that deploy
#: migrations use, so their longer timeout stays on their own session.
MIGRATION_POOL_SUFFIX = "_session"
#: Serving timeouts.  Direct connections send them as startup options;
#: behind PgBouncer they are role defaults with the same values.
POOLED_ROLE_TIMEOUTS = {
    "statement_timeout": "30s",
    "lock_timeout": "5s",
    "idle_in_transaction_session_timeout": "1min",
}
DIRECT_STARTUP_OPTIONS = (
    "-c statement_timeout=30000 -c lock_timeout=5000 -c idle_in_transaction_session_timeout=60000"
)


def database_pool_mode(value: object, name: str = "DATABASE_POOL_MODE") -> str:
    """Validate a pool mode setting (unset or empty means a direct connection).

    ``DATABASE_POOL_MODE`` describes ``DATABASE_URL``; ``READ_DATABASE_POOL_MODE``
    describes ``READ_DATABASE_URL`` independently, so reads can move behind the
    PgBouncer read alias (``<db>_replica``) in their own rolling deploy.
    """

    if value is None:
        return ""
    mode = _text(name, value, allow_empty=True).strip()
    if mode not in POOL_MODES:
        _fail(name, "invalid-pool-mode")
    return mode


def database_configuration(
    *,
    environment: RuntimeEnvironment,
    database_url: object,
    sqlite_fallback: str | Path | None = None,
    name: str = "DATABASE_URL",
    conn_max_age: int | None = None,
    conn_health_checks: bool = False,
    pool_mode: str = "",
) -> dict[str, Any]:
    """Build a database setting while keeping SQLite an explicit local/test choice.

    Connections persist for the worker's lifetime (``CONN_MAX_AGE=None``).  A
    new connection to the production primary costs ~115 ms at the median and
    up to ~370 ms (measured 8 Dec 2026 from the web host; the replica ~25 ms),
    and most requests are replica-routed GETs, so with a 600 s cap the rare
    write in a thread -- the emailed event confirmation link, a registration
    POST, a sign-in -- kept paying that reconnect.  TCP keepalives below detect
    a dead peer, and Django still drops a connection that errored.

    ``pool_mode="transaction"`` is for a URL that points at PgBouncer in
    transaction pooling mode (intake 2c77c9e3).  Consecutive transactions of
    one Django connection may then run on different server connections, so:

    * server-side cursors are disabled (``QuerySet.iterator()`` would
      otherwise open a named cursor that outlives its transaction);
    * no ``options`` startup parameter is sent.  PgBouncer rejects startup
      parameters it cannot track, and PostgreSQL does not report these
      timeouts, so it could not re-apply them per client.  The same
      timeouts are role defaults instead (``ALTER ROLE ... SET``, see
      ``POOLED_ROLE_TIMEOUTS``), which every server connection receives;
    * the client connection is local to the web host and cheap to reopen,
      so it is recycled every ``POOLED_CONN_MAX_AGE`` seconds and checked
      before reuse.  A PgBouncer restart or a cutover that drops clients
      then costs a reconnect instead of a failed request.
    """

    if pool_mode not in POOL_MODES:
        _fail("DATABASE_POOL_MODE", "invalid-pool-mode")
    if database_url is not None:
        database = parse_database_url(
            name,
            database_url,
            environment=environment,
            allow_sqlite=environment in {RuntimeEnvironment.LOCAL, RuntimeEnvironment.TEST},
            conn_max_age=conn_max_age,
            conn_health_checks=conn_health_checks,
        )
        if database.get("ENGINE") == "django.db.backends.postgresql" and environment in {
            RuntimeEnvironment.DEVELOPMENT,
            RuntimeEnvironment.PRODUCTION,
        }:
            options = database.setdefault("OPTIONS", {})
            if not isinstance(options, dict):
                _fail(name, "invalid-database-options")
            options.setdefault("connect_timeout", 5)
            options.setdefault("keepalives", 1)
            options.setdefault("keepalives_idle", 30)
            options.setdefault("keepalives_interval", 10)
            options.setdefault("keepalives_count", 3)
            if pool_mode == POOL_MODE_TRANSACTION:
                if "options" in options:
                    _fail(name, "pooled-database-startup-options")
                database["DISABLE_SERVER_SIDE_CURSORS"] = True
                database["CONN_MAX_AGE"] = POOLED_CONN_MAX_AGE
                database["CONN_HEALTH_CHECKS"] = True
            else:
                options.setdefault("options", DIRECT_STARTUP_OPTIONS)
        return database
    if environment not in {RuntimeEnvironment.LOCAL, RuntimeEnvironment.TEST}:
        _fail(name, "missing")
    if sqlite_fallback is None:
        _fail(name, "missing")
    if not isinstance(sqlite_fallback, (str, Path)):
        _fail(name, "invalid-sqlite-path")
    path = Path(sqlite_fallback)
    if not str(path):
        _fail(name, "invalid-sqlite-path")
    return {"ENGINE": "django.db.backends.sqlite3", "NAME": path}
