"""The parallel runner must report a failure it cannot pickle, not die on it."""

from __future__ import annotations

import pickle
import unittest

from django.test import SimpleTestCase

from test_support.django_runner import (
    IsolatedDiscoverRunner,
    PostgresDiscoverRunner,
    ResilientRemoteTestResult,
    ResilientRemoteTestRunner,
    _is_valid_template_sqlite,
    _save_template_atomic,
    read_shard_env,
    shard_for_test_id,
)
from test_support.parallel_failures import (
    ExcInfo,
    UnpicklableAssertionFailure,
    UnpicklableFailure,
    picklable_exc_info,
)


class Unshippable(AssertionError):
    """Deliberately unpicklable: pickling looks the class up by name and fails."""

    def __reduce__(self) -> tuple[object, ...]:
        raise TypeError("cannot pickle 'Unshippable' object")


class UnshippableRuntime(RuntimeError):
    """Unpicklable, and not an assertion, so it must stay an error."""

    def __reduce__(self) -> tuple[object, ...]:
        raise TypeError("cannot pickle 'UnshippableRuntime' object")


def _exc_info(exception: BaseException) -> ExcInfo:
    try:
        raise exception
    except BaseException as raised:  # noqa: BLE001 - the triple is the subject
        return type(raised), raised, raised.__traceback__


class PicklableExcInfoTests(SimpleTestCase):
    def test_a_picklable_triple_is_passed_through_untouched(self) -> None:
        err = (AssertionError, AssertionError("plain"), None)

        self.assertIs(picklable_exc_info("suite.Case.test_one", err), err)

    def test_an_unpicklable_triple_becomes_formatted_text(self) -> None:
        err = _exc_info(Unshippable("the real assertion nobody could read"))

        replacement = picklable_exc_info("suite.Case.test_one", err)

        self.assertIs(replacement[0], UnpicklableAssertionFailure)
        self.assertIsNone(replacement[2])
        message = str(replacement[1])
        self.assertIn("suite.Case.test_one", message)
        self.assertIn("the real assertion nobody could read", message)
        self.assertIn("Traceback (most recent call last)", message)
        self.assertIn("test_support/tests/test_django_runner.py", message)

    def test_an_assertion_stays_a_failure_and_anything_else_stays_an_error(self) -> None:
        assertion = picklable_exc_info("suite.Case.test_one", _exc_info(Unshippable("no")))
        other = picklable_exc_info("suite.Case.test_two", _exc_info(UnshippableRuntime("no")))

        self.assertTrue(issubclass(assertion[0], AssertionError))
        self.assertFalse(issubclass(other[0], AssertionError))
        self.assertIs(other[0], UnpicklableFailure)

    def test_the_replacement_survives_a_pickle_round_trip(self) -> None:
        replacement = picklable_exc_info(
            "suite.Case.test_one",
            _exc_info(Unshippable("the real assertion nobody could read")),
        )

        restored = pickle.loads(pickle.dumps(replacement))

        self.assertEqual(str(restored[1]), str(replacement[1]))


class ResilientRemoteRunTests(SimpleTestCase):
    def test_the_worker_ships_the_failure_instead_of_raising(self) -> None:
        # Defined here, not at module level, so discovery never runs it for real.
        class FailingCase(unittest.TestCase):
            def runTest(self) -> None:
                raise Unshippable("the real assertion nobody could read")

        suite = unittest.TestSuite([FailingCase()])

        result = ResilientRemoteTestRunner().run(suite)
        events = pickle.loads(pickle.dumps(result.events))

        recorded = [event for event in events if event[0] in {"addError", "addFailure"}]
        self.assertEqual(len(recorded), 1)
        message = str(recorded[0][2][1])
        self.assertIn("FailingCase.runTest", message)
        self.assertIn("the real assertion nobody could read", message)

    def test_the_isolated_runner_uses_the_resilient_result(self) -> None:
        suite_class = IsolatedDiscoverRunner.parallel_test_suite

        self.assertIs(suite_class.runner_class.resultclass, ResilientRemoteTestResult)

    def test_postgres_runner_clears_ttl_caches_between_tests_and_backs_test_postgres(self) -> None:
        import io
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch

        from core.ttl_cache import MonotonicTTLCache
        from test_support.runtime import TestRuntimeSafetyError

        self.assertIs(
            PostgresDiscoverRunner.parallel_test_suite.runner_class.resultclass,
            ResilientRemoteTestResult,
        )

        probe_cache: MonotonicTTLCache[str, str] = MonotonicTTLCache(ttl_seconds=60.0)
        seen_at_start: list[bool] = []

        class FirstCase(unittest.TestCase):
            def runTest(self) -> None:
                seen_at_start.append(probe_cache.holds("k"))
                probe_cache.get_or_compute("k", lambda: "leaked")
                assert probe_cache.holds("k")

        class SecondCase(unittest.TestCase):
            def runTest(self) -> None:
                seen_at_start.append(probe_cache.holds("k"))

        probe_cache.get_or_compute("k", lambda: "preexisting")
        stream = io.StringIO()

        class QuietTextRunner(unittest.TextTestRunner):
            def __init__(self, **kwargs: object) -> None:
                super().__init__(stream=stream, verbosity=0, resultclass=kwargs.get("resultclass"))  # type: ignore[arg-type]

        runner = PostgresDiscoverRunner(verbosity=0, interactive=False)
        runner.test_runner = QuietTextRunner  # type: ignore[assignment]
        result = runner.run_suite(unittest.TestSuite([FirstCase(), SecondCase()]))
        self.assertTrue(result.wasSuccessful())
        self.assertEqual(seen_at_start, [False, False])
        self.assertFalse(probe_cache.holds("k"))

        with patch(
            "test_support.django_runner.connections.all",
            return_value=[SimpleNamespace(vendor="sqlite")],
        ):
            with self.assertRaises(TestRuntimeSafetyError):
                PostgresDiscoverRunner._validate_connections()

        with patch(
            "test_support.django_runner.connections.all",
            return_value=[SimpleNamespace(vendor="postgresql")],
        ):
            PostgresDiscoverRunner._validate_connections()

        pg_settings = (
            Path(__file__).resolve().parents[2] / "website" / "settings" / "test_postgres.py"
        ).read_text(encoding="utf-8")
        self.assertIn(
            'TEST_RUNNER = "test_support.django_runner.PostgresDiscoverRunner"',
            pg_settings,
        )


class ShardingAndTemplateCacheTests(SimpleTestCase):
    def test_sharding_partitions_every_test_deterministically_with_no_overlap_or_drop(self) -> None:
        ids = [f"courses.tests.test_flow.FlowTests.test_{i}" for i in range(50)]
        for shard_count in (2, 3, 4):
            buckets: dict[int, set[str]] = {idx: set() for idx in range(1, shard_count + 1)}
            for test_id in ids:
                bucket = shard_for_test_id(test_id, shard_count)
                self.assertGreaterEqual(bucket, 1)
                self.assertLessEqual(bucket, shard_count)
                self.assertEqual(bucket, shard_for_test_id(test_id, shard_count))
                buckets[bucket].add(test_id)
            union = set().union(*buckets.values())
            self.assertEqual(union, set(ids))
            self.assertEqual(sum(len(b) for b in buckets.values()), len(ids))

    def test_read_shard_env_validates_fail_closed(self) -> None:
        import os
        from unittest.mock import patch

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TEST_SHARD_COUNT", None)
            os.environ.pop("TEST_SHARD_INDEX", None)
            self.assertIsNone(read_shard_env())

        with patch.dict(os.environ, {"TEST_SHARD_COUNT": "1"}, clear=False):
            self.assertIsNone(read_shard_env())

        with patch.dict(
            os.environ, {"TEST_SHARD_COUNT": "4", "TEST_SHARD_INDEX": "2"}, clear=False
        ):
            self.assertEqual(read_shard_env(), (2, 4))

        with patch.dict(os.environ, {"TEST_SHARD_COUNT": "4"}, clear=False):
            os.environ.pop("TEST_SHARD_INDEX", None)
            with self.assertRaises(ValueError):
                read_shard_env()

        for bad_index in ("0", "5", "-1"):
            with patch.dict(
                os.environ,
                {"TEST_SHARD_COUNT": "4", "TEST_SHARD_INDEX": bad_index},
                clear=False,
            ):
                with self.assertRaises(ValueError):
                    read_shard_env()

    def test_template_sqlite_validation_and_atomic_save(self) -> None:
        import sqlite3
        import tempfile
        from pathlib import Path

        scratch = Path(__file__).resolve().parents[2] / ".tmp"
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as tmp:
            root = Path(tmp)
            missing = root / "missing.sqlite3"
            self.assertFalse(_is_valid_template_sqlite(missing))

            empty = root / "empty.sqlite3"
            empty.write_bytes(b"")
            self.assertFalse(_is_valid_template_sqlite(empty))

            incomplete = root / "incomplete.sqlite3"
            with sqlite3.connect(incomplete.as_posix()) as conn:
                conn.execute("CREATE TABLE django_migrations (id INTEGER PRIMARY KEY)")
                conn.execute("INSERT INTO django_migrations VALUES (1)")
            self.assertFalse(_is_valid_template_sqlite(incomplete))

            valid_src = root / "valid_src.sqlite3"
            with sqlite3.connect(valid_src.as_posix()) as conn:
                conn.execute("CREATE TABLE django_migrations (id INTEGER PRIMARY KEY)")
                conn.execute("INSERT INTO django_migrations VALUES (1)")
                conn.execute("CREATE TABLE events_event (id INTEGER PRIMARY KEY)")
                conn.execute("INSERT INTO events_event VALUES (1)")
            dest = root / "nested" / "template.sqlite3"
            _save_template_atomic(valid_src, dest)
            self.assertTrue(_is_valid_template_sqlite(dest))
