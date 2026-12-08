"""Deployed PostgreSQL connections have bounded connection and statement waits."""

from pathlib import Path
from typing import Any

from django.test import SimpleTestCase

from core.bootstrap import (
    POOLED_CONN_MAX_AGE,
    BootstrapConfigurationError,
    RuntimeEnvironment,
    database_configuration,
    database_pool_mode,
)


class DatabaseTimeoutDefaultsTests(SimpleTestCase):
    database_url = "postgresql://user:password@db.example.invalid/site"

    def database(
        self,
        environment: RuntimeEnvironment,
        database_url: str | None = None,
    ) -> dict[str, Any]:
        return database_configuration(
            environment=environment,
            database_url=database_url or self.database_url,
        )

    def test_deployed_postgresql_settings_have_bounded_timeouts(self) -> None:
        for environment in (RuntimeEnvironment.DEVELOPMENT, RuntimeEnvironment.PRODUCTION):
            with self.subTest(environment=environment):
                options = self.database(environment)["OPTIONS"]

                self.assertEqual(options["connect_timeout"], 5)
                self.assertEqual(
                    options["options"],
                    "-c statement_timeout=30000 "
                    "-c lock_timeout=5000 "
                    "-c idle_in_transaction_session_timeout=60000",
                )

    def test_explicit_postgresql_timeouts_are_preserved(self) -> None:
        database = self.database(
            RuntimeEnvironment.PRODUCTION,
            "postgresql://user:password@db.example.invalid/site"
            "?connect_timeout=9&options=-c%20statement_timeout%3D60000",
        )

        self.assertEqual(database["OPTIONS"]["connect_timeout"], 9)
        self.assertEqual(database["OPTIONS"]["options"], "-c statement_timeout=60000")

    def test_local_sqlite_settings_do_not_receive_postgresql_options(self) -> None:
        database = database_configuration(
            environment=RuntimeEnvironment.LOCAL,
            database_url=None,
            sqlite_fallback=Path(".tmp/local.sqlite3"),
        )

        self.assertEqual(
            database,
            {"ENGINE": "django.db.backends.sqlite3", "NAME": Path(".tmp/local.sqlite3")},
        )

    def test_deployed_postgresql_uses_persistent_connections_without_per_request_health_check(
        self,
    ) -> None:
        for environment in (RuntimeEnvironment.DEVELOPMENT, RuntimeEnvironment.PRODUCTION):
            with self.subTest(environment=environment):
                database = self.database(environment)
                self.assertIsNone(database["CONN_MAX_AGE"])
                self.assertFalse(database["CONN_HEALTH_CHECKS"])
                self.assertEqual(database["OPTIONS"]["keepalives"], 1)
                self.assertEqual(database["OPTIONS"]["keepalives_idle"], 30)
                self.assertEqual(database["OPTIONS"]["keepalives_interval"], 10)
                self.assertEqual(database["OPTIONS"]["keepalives_count"], 3)


class PooledDatabaseConfigurationTests(SimpleTestCase):
    """DATABASE_POOL_MODE=transaction: Django behind PgBouncer (intake 2c77c9e3)."""

    database_url = "postgresql://user:password@pgbouncer.example.invalid:6432/site"

    def pooled(self, environment: RuntimeEnvironment, database_url: str | None = None):
        return database_configuration(
            environment=environment,
            database_url=database_url or self.database_url,
            pool_mode="transaction",
        )

    def test_pooled_connection_is_safe_for_transaction_pooling(self) -> None:
        for environment in (RuntimeEnvironment.DEVELOPMENT, RuntimeEnvironment.PRODUCTION):
            with self.subTest(environment=environment):
                database = self.pooled(environment)

                self.assertTrue(database["DISABLE_SERVER_SIDE_CURSORS"])
                self.assertNotIn("options", database["OPTIONS"])
                self.assertEqual(database["CONN_MAX_AGE"], POOLED_CONN_MAX_AGE)
                self.assertTrue(database["CONN_HEALTH_CHECKS"])
                self.assertEqual(database["OPTIONS"]["connect_timeout"], 5)
                self.assertEqual(database["OPTIONS"]["keepalives"], 1)

    def test_pooled_url_must_not_carry_startup_options(self) -> None:
        with self.assertRaises(BootstrapConfigurationError) as raised:
            self.pooled(
                RuntimeEnvironment.PRODUCTION,
                self.database_url + "?options=-c%20statement_timeout%3D60000",
            )

        self.assertIn("pooled-database-startup-options", str(raised.exception))
        self.assertNotIn("password", str(raised.exception))

    def test_direct_connection_is_unchanged_without_pool_mode(self) -> None:
        database = database_configuration(
            environment=RuntimeEnvironment.PRODUCTION,
            database_url=self.database_url,
            pool_mode="",
        )

        self.assertFalse(database["DISABLE_SERVER_SIDE_CURSORS"])
        self.assertIsNone(database["CONN_MAX_AGE"])
        self.assertIn("statement_timeout=30000", database["OPTIONS"]["options"])

    def test_pool_mode_values(self) -> None:
        self.assertEqual(database_pool_mode(None), "")
        self.assertEqual(database_pool_mode(""), "")
        self.assertEqual(database_pool_mode(" transaction "), "transaction")
        for value in ("session", "statement", "TRANSACTION"):
            with self.subTest(value=value), self.assertRaises(BootstrapConfigurationError):
                database_pool_mode(value)

    def test_read_pool_mode_errors_name_their_own_setting(self) -> None:
        with self.assertRaises(BootstrapConfigurationError) as raised:
            database_pool_mode("session", "READ_DATABASE_POOL_MODE")
        self.assertIn("READ_DATABASE_POOL_MODE", str(raised.exception))
