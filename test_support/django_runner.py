from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from django.conf import settings
from django.db import connections
from django.db.backends.sqlite3.creation import DatabaseCreation
from django.test import utils as django_test_utils
from django.test.runner import (
    DiscoverRunner,
    ParallelTestSuite,
    RemoteTestResult,
    RemoteTestRunner,
    partition_suite_by_case,
)

from .email_backend import SYNTHETIC_EMAIL_BACKEND, reset_capture_mailbox
from .network import NetworkGuard
from .parallel_failures import ExcInfo, picklable_exc_info
from .reference_data import load_reviewed_reference_data
from .runtime import TestRuntime, TestRuntimeSafetyError

TEMPLATE_CACHE_ENV = "DTC_TEST_DB_TEMPLATE_CACHE"


def shard_for_test_id(test_id: str, shard_count: int) -> int:
    """Return the deterministic 1-based shard index for ``test_id``."""

    digest = hashlib.sha256(test_id.encode("utf-8")).hexdigest()
    return (int(digest, 16) % shard_count) + 1


def read_shard_env() -> tuple[int, int] | None:
    """Parse ``TEST_SHARD_INDEX`` / ``TEST_SHARD_COUNT`` from ``os.environ``.

    Returns ``(index, count)`` when sharding is active (``count > 1``), or
    ``None`` when unset or ``<= 1``.  Invalid values raise ``ValueError`` so a
    misconfigured workflow fails closed rather than silently dropping tests.
    """

    raw_count = os.environ.get("TEST_SHARD_COUNT", "").strip()
    if not raw_count:
        return None
    count = int(raw_count)
    if count <= 1:
        return None
    raw_index = os.environ.get("TEST_SHARD_INDEX", "").strip()
    if not raw_index:
        raise ValueError(
            "TEST_SHARD_COUNT is set but TEST_SHARD_INDEX is missing; "
            "set both (1-based index) or neither."
        )
    index = int(raw_index)
    if not 1 <= index <= count:
        raise ValueError(
            f"TEST_SHARD_INDEX={index} out of range for "
            f"TEST_SHARD_COUNT={count} (expected 1..{count})."
        )
    return index, count


def _is_valid_template_sqlite(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size == 0:
        return False
    try:
        with sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True) as conn:
            applied = conn.execute("SELECT COUNT(*) FROM django_migrations").fetchone()
            events = conn.execute("SELECT COUNT(*) FROM events_event").fetchone()
            return bool(applied and applied[0] > 0 and events and events[0] > 0)
    except sqlite3.Error:
        return False


def _sqlite_backup_copy(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(source.as_posix()) as src_conn:
        with sqlite3.connect(destination.as_posix()) as dst_conn:
            src_conn.backup(dst_conn)


def _save_template_atomic(source: Path, template_path: Path) -> None:
    template_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=template_path.parent.as_posix(),
        prefix=f".{template_path.name}.",
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        _sqlite_backup_copy(source, tmp_path)
        os.replace(tmp_path, template_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


class IsolatedSQLiteCreation(DatabaseCreation):
    def create_test_db(
        self,
        verbosity: int = 1,
        autoclobber: bool = False,
        serialize: bool = True,
        keepdb: bool = False,
    ) -> str:
        """Build the test database and fill it before anything copies it.

        ``django.test.utils.setup_databases`` clones this database once per
        ``--parallel`` worker, and serializes it for ``serialized_rollback``,
        the moment this method returns.  Reviewed reference content therefore
        has to be in the database by then: loaded any later it exists only in
        the database no worker ever connects to.

        When ``DTC_TEST_DB_TEMPLATE_CACHE`` points to a valid cached template
        SQLite file (keyed on all migration and reference-data digests in CI),
        we restore directly into this run's owned isolated worker DB path in
        milliseconds instead of rerunning every migration and JSON fixture load
        from scratch, while preserving complete per-run and per-worker file
        isolation.
        """

        raw_template = os.environ.get(TEMPLATE_CACHE_ENV, "").strip()
        template_path = Path(raw_template) if raw_template else None

        if template_path is not None and _is_valid_template_sqlite(template_path):
            test_database_name = str(self._get_test_db_name())  # type: ignore[attr-defined]
            if verbosity >= 1:
                print(f"Restoring isolated test database from cached template {template_path}...")
            self.connection.close()
            self.connection.settings_dict["NAME"] = test_database_name
            target_path = Path(test_database_name)
            target_path.unlink(missing_ok=True)
            _sqlite_backup_copy(template_path, target_path)
            self.connection.ensure_connection()
            if serialize:
                self.connection._test_serialized_contents = (  # type: ignore[attr-defined]
                    self.serialize_db_to_string()
                )
            return test_database_name

        # Pass serialize=False to super() so reference data is included before
        # any serialized_rollback snapshot is captured below.
        name = super().create_test_db(
            verbosity=verbosity,
            autoclobber=autoclobber,
            serialize=False,
            keepdb=keepdb,
        )
        load_reviewed_reference_data()
        if serialize:
            self.connection._test_serialized_contents = (  # type: ignore[attr-defined]
                self.serialize_db_to_string()
            )
        if template_path is not None:
            self.connection.close()
            _save_template_atomic(Path(str(name)), template_path)
            self.connection.ensure_connection()
        return str(name)

    def get_test_db_clone_settings(self, suffix: str) -> dict[str, Any]:
        runtime: TestRuntime = settings.TEST_RUNTIME
        layout = runtime.worker(f"django-{suffix}")
        path = runtime.assert_database_path(layout.database, worker_id=layout.worker_id)
        return {
            **self.connection.settings_dict,
            "NAME": path,
            "TEST": {**self.connection.settings_dict.get("TEST", {}), "NAME": path},
        }


class ResilientRemoteTestResult(RemoteTestResult):
    """Never let an unpicklable failure take the whole parallel run down.

    Django ships each worker failure to the main process as a pickled
    ``exc_info`` triple and re-raises whatever pickling error it hits, which
    aborts every remaining test and prints no assertion.  Replacing the triple
    with formatted text first means the run reports the failing test and its
    traceback and carries on to the next one.

    Also clears process-local read caches before and after every test inside
    each parallel worker process (the main-process ``CacheClearingResult``
    never runs inside forked workers).
    """

    def startTest(self, test: Any) -> None:
        from test_support.cache_clearing import clear_all_read_caches

        clear_all_read_caches()
        super().startTest(test)

    def stopTest(self, test: Any) -> None:
        from test_support.cache_clearing import clear_all_read_caches

        try:
            super().stopTest(test)
        finally:
            clear_all_read_caches()

    def addError(self, test: Any, err: ExcInfo) -> None:
        super().addError(test, picklable_exc_info(test, err))

    def addFailure(self, test: Any, err: ExcInfo) -> None:
        super().addFailure(test, picklable_exc_info(test, err))

    def addExpectedFailure(self, test: Any, err: ExcInfo) -> None:
        super().addExpectedFailure(test, picklable_exc_info(test, err))

    def addSubTest(self, test: Any, subtest: Any, err: ExcInfo | None) -> None:
        if err is not None:
            err = picklable_exc_info(test, err)
        super().addSubTest(test, subtest, err)


class ResilientRemoteTestRunner(RemoteTestRunner):
    resultclass = ResilientRemoteTestResult


class ResilientParallelTestSuite(ParallelTestSuite):
    runner_class = ResilientRemoteTestRunner


class _CacheIsolatedDiscoverRunner(DiscoverRunner):
    """Base runner providing sharding, per-test read-cache clearing, and network denial."""

    parallel_test_suite = ResilientParallelTestSuite
    _network_guard: NetworkGuard | None = None

    def build_suite(self, test_labels: Any = None, **kwargs: Any) -> Any:
        suite = super().build_suite(test_labels=test_labels, **kwargs)
        shard = read_shard_env()
        if shard is None:
            return suite
        index, count = shard
        all_cases = list(django_test_utils.iter_test_cases(suite))  # type: ignore[attr-defined]
        kept_cases = [test for test in all_cases if shard_for_test_id(test.id(), count) == index]
        self.log(
            f"Test sharding active: shard {index}/{count} selected "
            f"{len(kept_cases)} of {len(all_cases)} test(s).",
            level=1,
        )
        kept: Any = self.test_suite(kept_cases)
        if self.parallel > 1:
            subsuites = partition_suite_by_case(kept)
            processes = min(self.parallel, len(subsuites))
            self.parallel = processes
            if processes > 1:
                parallel_cls: Any = self.parallel_test_suite
                kept = parallel_cls(
                    subsuites,
                    processes,
                    self.failfast,
                    self.debug_mode,
                    self.buffer,
                )
        return kept

    def setup_test_environment(self, **kwargs: Any) -> None:
        self._validate_connections()
        self._network_guard = NetworkGuard()
        self._network_guard.__enter__()
        try:
            super().setup_test_environment(**kwargs)
            settings.EMAIL_BACKEND = SYNTHETIC_EMAIL_BACKEND
            reset_capture_mailbox()
        except BaseException:
            self._network_guard.__exit__(None, None, None)
            self._network_guard = None
            raise

    def run_suite(self, suite: Any, **kwargs: Any) -> Any:
        """Run the suite with per-test read-cache isolation.

        ``manage.py test`` does not run pytest fixtures, so without this a
        test that writes rows directly (``update()``, ``delete()``, disabling
        a source) or renders public chrome leaves its stamp/TTL/lru entries for
        the next test (see ``test_support/cache_clearing.py``). Clearing in the
        result's ``startTest``/``stopTest`` covers every ``TestCase`` and
        ``TransactionTestCase`` even when a test class overrides ``setUp``
        without ``super()``.
        """

        from test_support.cache_clearing import clear_all_read_caches

        runner_kwargs = self.get_test_runner_kwargs()
        base_result_class = runner_kwargs.pop("resultclass", None)
        if base_result_class is None:
            import unittest

            base_result_class = unittest.TextTestResult

        class CacheClearingResult(base_result_class):  # type: ignore[valid-type,misc]
            def startTest(self, test: Any) -> None:
                clear_all_read_caches()
                super().startTest(test)  # type: ignore[safe-super]

            def stopTest(self, test: Any) -> None:
                try:
                    super().stopTest(test)  # type: ignore[safe-super]
                finally:
                    clear_all_read_caches()

        runner = self.test_runner(resultclass=CacheClearingResult, **runner_kwargs)
        return runner.run(suite)

    def teardown_test_environment(self, **kwargs: Any) -> None:
        try:
            super().teardown_test_environment(**kwargs)
        finally:
            if self._network_guard is not None:
                self._network_guard.__exit__(None, None, None)
                self._network_guard = None
            connections.close_all()
            runtime = getattr(settings, "TEST_RUNTIME", None)
            if runtime is not None:
                runtime.cleanup()

    @staticmethod
    def _validate_connections() -> None:
        raise NotImplementedError


class IsolatedDiscoverRunner(_CacheIsolatedDiscoverRunner):
    """Django runner with owned SQLite clones, sharding, and external-network denial."""

    def setup_databases(self, **kwargs: Any) -> Any:
        self._validate_connections()
        for connection in connections.all():
            connection.creation.__class__ = IsolatedSQLiteCreation
        return super().setup_databases(**kwargs)

    @staticmethod
    def _validate_connections() -> None:
        for connection in connections.all():
            if connection.vendor != "sqlite":
                raise TestRuntimeSafetyError("ordinary Django tests require isolated SQLite")
            runtime: TestRuntime = settings.TEST_RUNTIME
            runtime.assert_database_path(
                connection.settings_dict["NAME"],
                worker_id=connection.settings_dict.get("DTC_WORKER_ID", "main"),
            )


class PostgresDiscoverRunner(_CacheIsolatedDiscoverRunner):
    """PostgreSQL regression runner with per-test read-cache clearing and network denial."""

    @staticmethod
    def _validate_connections() -> None:
        for connection in connections.all():
            if connection.vendor != "postgresql":
                raise TestRuntimeSafetyError(
                    "PostgreSQL regression tests require a postgresql database connection"
                )
