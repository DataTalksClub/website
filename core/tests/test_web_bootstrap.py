from __future__ import annotations

import os
from unittest.mock import MagicMock, call, patch

from django.core.management import call_command as real_call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

from core.management.commands.web_bootstrap import (
    Command,
    _migration_options,
    _set_migration_timeout,
)


@patch.dict(os.environ, {"DATABASE_POOL_MODE": ""})
class WebBootstrapTests(SimpleTestCase):
    def test_migration_timeout_overrides_url_timeout_and_preserves_other_options(self) -> None:
        self.assertEqual(
            _migration_options(
                "-c statement_timeout=30000 -c lock_timeout=5000 "
                "-c idle_in_transaction_session_timeout=60000"
            ),
            "-c statement_timeout=30000 -c lock_timeout=5000 "
            "-c idle_in_transaction_session_timeout=60000 -c statement_timeout=120000",
        )

    @patch("core.management.commands.web_bootstrap.call_command")
    @patch("core.management.commands.web_bootstrap.connections")
    def test_preflight_then_migration_use_one_connection_configuration(
        self,
        connections,
        call_command,
    ) -> None:
        database = connections.__getitem__.return_value
        database.vendor = "postgresql"
        database.settings_dict = {
            "OPTIONS": {"options": "-c statement_timeout=30000 -c lock_timeout=5000"}
        }
        command = Command()

        command.handle(noinput=True)

        self.assertEqual(
            [item.args[0] for item in call_command.call_args_list],
            ["check", "db_preflight", "migrate"],
        )
        self.assertEqual(
            database.settings_dict["OPTIONS"]["options"],
            "-c statement_timeout=30000 -c lock_timeout=5000 -c statement_timeout=120000",
        )
        database.close.assert_called_once_with()
        self.assertEqual(
            call_command.call_args_list[-1],
            call(
                "migrate",
                interactive=False,
                skip_checks=True,
                stdout=command.stdout,
                stderr=command.stderr,
            ),
        )

    @patch("core.management.commands.web_bootstrap.call_command")
    @patch("core.management.commands.web_bootstrap.connections")
    def test_preflight_failure_stops_before_migration(self, connections, call_command) -> None:
        database = connections.__getitem__.return_value
        database.vendor = "postgresql"
        database.settings_dict = {"OPTIONS": {}}
        call_command.side_effect = [None, CommandError("preflight failed")]

        with self.assertRaisesMessage(CommandError, "preflight failed"):
            Command().handle(noinput=True)

        self.assertEqual(
            [item.args[0] for item in call_command.call_args_list],
            ["check", "db_preflight"],
        )

    @patch("django.core.management.commands.migrate.Command.handle", return_value="")
    @patch("core.management.commands.web_bootstrap.connections")
    def test_migrate_accepts_the_options_bootstrap_passes(self, connections, migrate) -> None:
        database = connections.__getitem__.return_value
        database.vendor = "postgresql"
        database.settings_dict = {"OPTIONS": {}}

        def dispatch(name, *args, **kwargs):
            # Only migrate runs for real, so Django validates its option names.
            if name == "migrate":
                return real_call_command(name, *args, **kwargs)
            return None

        with patch("core.management.commands.web_bootstrap.call_command", side_effect=dispatch):
            Command().handle(noinput=True)

        migrate.assert_called_once()
        self.assertFalse(migrate.call_args.kwargs["interactive"])


def _pooled_database(connections, timeouts):
    database = connections.__getitem__.return_value
    database.vendor = "postgresql"
    database.settings_dict = {"NAME": "website", "OPTIONS": {}}
    cursor = database.cursor.return_value.__enter__.return_value
    cursor.fetchone.side_effect = [(value,) for value in timeouts]
    return database, cursor


@patch.dict(os.environ, {"DATABASE_POOL_MODE": "transaction"})
class PooledWebBootstrapTests(SimpleTestCase):
    """Behind PgBouncer, migrations run on the session pool (intake 2c77c9e3)."""

    @patch("core.management.commands.web_bootstrap.connection_created")
    @patch("core.management.commands.web_bootstrap.call_command")
    @patch("core.management.commands.web_bootstrap.connections")
    def test_migrations_use_session_alias_after_role_timeouts_check(
        self, connections, call_command, connection_created
    ) -> None:
        database, cursor = _pooled_database(connections, ["30s", "5s", "1min"])

        Command().handle(noinput=True)

        self.assertEqual(
            [item.args[0] for item in cursor.execute.call_args_list],
            [
                "SHOW statement_timeout",
                "SHOW lock_timeout",
                "SHOW idle_in_transaction_session_timeout",
            ],
        )
        self.assertEqual(database.settings_dict["NAME"], "website_session")
        self.assertNotIn("options", database.settings_dict["OPTIONS"])
        database.close.assert_called_once_with()
        self.assertEqual(
            [item.args[0] for item in call_command.call_args_list],
            ["check", "db_preflight", "migrate"],
        )
        connection_created.connect.assert_called_once_with(_set_migration_timeout)
        connection_created.disconnect.assert_called_once_with(_set_migration_timeout)

    @patch("core.management.commands.web_bootstrap.call_command")
    @patch("core.management.commands.web_bootstrap.connections")
    def test_missing_role_timeouts_stop_before_migration(self, connections, call_command) -> None:
        database, _cursor = _pooled_database(connections, ["0", "0", "0"])

        with self.assertRaisesMessage(CommandError, "ALTER ROLE"):
            Command().handle(noinput=True)

        self.assertEqual(
            [item.args[0] for item in call_command.call_args_list],
            ["check", "db_preflight"],
        )
        self.assertEqual(database.settings_dict["NAME"], "website")

    def test_migration_timeout_is_set_on_each_new_default_connection(self) -> None:
        connection = MagicMock(alias="default")
        other = MagicMock(alias="replica")

        _set_migration_timeout(sender=None, connection=connection)
        _set_migration_timeout(sender=None, connection=other)

        connection.cursor.return_value.__enter__.return_value.execute.assert_called_once_with(
            "SET statement_timeout = 120000"
        )
        other.cursor.assert_not_called()


_REPLICA_DATABASES: dict[str, dict[str, object]] = {"default": {}, "replica": {}}


@patch.dict(os.environ, {"DATABASE_POOL_MODE": "transaction"})
class PooledReplicaPreflightTests(SimpleTestCase):
    """READ_DATABASE_URL behind the PgBouncer read alias is checked before serving."""

    def _run(self, connections, call_command, timeouts):
        database = MagicMock(vendor="postgresql")
        database.settings_dict = {"NAME": "website", "OPTIONS": {}}
        database.cursor.return_value.__enter__.return_value.fetchone.side_effect = [
            ("30s",),
            ("5s",),
            ("1min",),
        ]
        replica = MagicMock()
        replica.cursor.return_value.__enter__.return_value.fetchone.side_effect = [
            (value,) for value in timeouts
        ]
        connections.__getitem__.side_effect = {"default": database, "replica": replica}.get
        with patch("core.management.commands.web_bootstrap.connection_created"):
            Command().handle(noinput=True)
        return database, replica

    @patch.dict(os.environ, {"READ_DATABASE_POOL_MODE": "transaction"})
    @patch("core.management.commands.web_bootstrap.call_command")
    @patch("core.management.commands.web_bootstrap.connections")
    def test_pooled_replica_with_role_timeouts_passes(self, connections, call_command) -> None:
        with self.settings(DATABASES=_REPLICA_DATABASES):
            _database, replica = self._run(connections, call_command, ["30s", "5s", "1min"])

        replica_cursor = replica.cursor.return_value.__enter__.return_value
        self.assertEqual(
            [item.args[0] for item in replica_cursor.execute.call_args_list],
            [
                "SHOW statement_timeout",
                "SHOW lock_timeout",
                "SHOW idle_in_transaction_session_timeout",
            ],
        )
        replica.close.assert_called_once_with()
        self.assertEqual(
            [item.args[0] for item in call_command.call_args_list],
            ["check", "db_preflight", "migrate"],
        )

    @patch.dict(os.environ, {"READ_DATABASE_POOL_MODE": "transaction"})
    @patch("core.management.commands.web_bootstrap.call_command")
    @patch("core.management.commands.web_bootstrap.connections")
    def test_pooled_replica_without_role_timeouts_stops_the_start(
        self, connections, call_command
    ) -> None:
        with self.settings(DATABASES=_REPLICA_DATABASES):
            with self.assertRaisesMessage(CommandError, "ALTER ROLE"):
                self._run(connections, call_command, ["0", "0", "0"])

        self.assertEqual(
            [item.args[0] for item in call_command.call_args_list],
            ["check", "db_preflight"],
        )

    @patch.dict(os.environ, {"READ_DATABASE_POOL_MODE": ""})
    @patch("core.management.commands.web_bootstrap.call_command")
    @patch("core.management.commands.web_bootstrap.connections")
    def test_direct_replica_is_not_checked(self, connections, call_command) -> None:
        with self.settings(DATABASES=_REPLICA_DATABASES):
            _database, replica = self._run(connections, call_command, [])

        replica.cursor.assert_not_called()
