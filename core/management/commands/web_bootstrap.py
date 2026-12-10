"""Run deployment checks and migrations in one process with a bounded timeout."""

from __future__ import annotations

import os
from typing import Any

from django.conf import settings
from django.core.management import BaseCommand, call_command
from django.core.management.base import CommandError
from django.db import connections
from django.db.backends.signals import connection_created

from core.bootstrap import (
    MIGRATION_POOL_SUFFIX,
    POOL_MODE_TRANSACTION,
    POOLED_ROLE_TIMEOUTS,
    database_pool_mode,
)

MIGRATION_STATEMENT_TIMEOUT = "120000"


def _migration_options(options: object) -> str:
    """Append the migration timeout while preserving URL-supplied options."""

    if options is None:
        options = ""
    if not isinstance(options, str):
        raise CommandError("PostgreSQL migration options must be a string.")
    return f"{options} -c statement_timeout={MIGRATION_STATEMENT_TIMEOUT}".strip()


def _require_role_timeouts(database: Any) -> None:
    """Fail the start unless the role defaults carry the serving timeouts.

    Behind PgBouncer no startup options are sent (core.bootstrap), so a role
    without ``ALTER ROLE ... SET`` would serve with no statement timeout.
    """

    with database.cursor() as cursor:
        actual = {}
        for setting in POOLED_ROLE_TIMEOUTS:
            cursor.execute(f"SHOW {setting}")
            actual[setting] = cursor.fetchone()[0]
    if actual != POOLED_ROLE_TIMEOUTS:
        raise CommandError(
            f"Pooled database role timeouts are {actual}; expected {POOLED_ROLE_TIMEOUTS}. "
            "Set them with ALTER ROLE ... SET before routing through PgBouncer."
        )


def _require_pooled_replica(stdout: Any) -> None:
    """Fail the start unless the pooled read alias answers with the role timeouts.

    Readiness checks only ``default``, so a broken ``READ_DATABASE_URL`` behind
    PgBouncer (``READ_DATABASE_POOL_MODE=transaction``) would pass the health
    check and then fail replica-routed GETs.  Checking it here keeps such a
    candidate out of the rolling deploy.  A direct replica URL is not checked,
    as before: a standby outage must not block deploys of the primary path.
    """

    if "replica" not in settings.DATABASES:
        return
    mode = database_pool_mode(os.environ.get("READ_DATABASE_POOL_MODE"), "READ_DATABASE_POOL_MODE")
    if mode != POOL_MODE_TRANSACTION:
        return
    replica = connections["replica"]
    try:
        _require_role_timeouts(replica)
    finally:
        replica.close()
    stdout.write("Replica preflight PASS (pooled read alias)")


def _set_migration_timeout(sender: object, connection: Any, **kwargs: object) -> None:
    del sender, kwargs
    if connection.alias == "default":
        with connection.cursor() as cursor:
            cursor.execute(f"SET statement_timeout = {MIGRATION_STATEMENT_TIMEOUT}")


class Command(BaseCommand):
    help = "Validate the deploy database and apply migrations before web startup"
    requires_system_checks = []

    def add_arguments(self, parser) -> None:
        parser.add_argument("--noinput", action="store_true")

    def handle(self, *args, **options) -> None:
        del args

        # Run Django checks once. The called management commands skip their
        # own system checks so startup does not repeat this Django bootstrap.
        call_command("check", stdout=self.stdout, stderr=self.stderr)
        call_command("db_preflight", skip_checks=True, stdout=self.stdout, stderr=self.stderr)
        _require_pooled_replica(self.stdout)

        database = connections["default"]
        if database.vendor != "postgresql":
            raise CommandError("Deploy migrations require PostgreSQL.")

        pooled = database_pool_mode(os.environ.get("DATABASE_POOL_MODE")) == POOL_MODE_TRANSACTION
        if pooled:
            _require_role_timeouts(database)
            # A session SET in the transaction pool would leak onto server
            # connections other clients reuse.  PgBouncer's "<name>_session"
            # alias is a session-mode pool on the same database: the SET
            # stays on this client's server connection and DISCARD ALL
            # clears it on release.
            database.settings_dict["NAME"] = (
                f"{database.settings_dict['NAME']}{MIGRATION_POOL_SUFFIX}"
            )
            connection_created.connect(_set_migration_timeout)
        else:
            database_options = database.settings_dict.setdefault("OPTIONS", {})
            if not isinstance(database_options, dict):
                raise CommandError("PostgreSQL database options must be a mapping.")
            database_options["options"] = _migration_options(database_options.get("options"))
        # db_preflight opened the connection with the ordinary serving timeout.
        # Reconnect so PostgreSQL receives the migration-only timeout.
        database.close()

        try:
            call_command(
                "migrate",
                # call_command takes the dest name; migrate has no "noinput" option.
                interactive=not options["noinput"],
                skip_checks=True,
                stdout=self.stdout,
                stderr=self.stderr,
            )
        finally:
            if pooled:
                connection_created.disconnect(_set_migration_timeout)
