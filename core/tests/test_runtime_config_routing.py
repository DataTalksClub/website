"""``core.runtime_config`` reads through the router (intake 8b1768de).

The stamp aggregate used to be pinned to the primary, so nearly every
signed-in GET paid one primary round trip for it.  These tests pin that the
stamp and the values follow the router, that an explicit alias still wins,
and that a value read from the standby is never cached under a stamp read
from the primary (the standby could be a few ms behind it).
"""

from __future__ import annotations

from unittest.mock import patch

from django.test import SimpleTestCase

from core import runtime_config
from core.models import OperationalSetting

_KEY = next(iter(runtime_config._stamped_definitions()))


class RuntimeConfigRoutingTests(SimpleTestCase):
    def setUp(self) -> None:
        runtime_config.reset_runtime_settings_cache()
        self.addCleanup(runtime_config.reset_runtime_settings_cache)
        self.stamps: list[str] = []
        self.values: list[str] = []

    def _read_stamp(self, *, using: str) -> tuple[int, str]:
        self.stamps.append(using)
        return (1, "2026-12-08T00:00:00")

    def _resolve(self, definition, *, using: str):
        self.values.append(using)
        return (f"value-from-{using}", runtime_config.DATABASE_LAYER)

    def _patched(self, alias: str):
        return (
            patch.object(runtime_config, "_read_stamp", side_effect=self._read_stamp),
            patch.object(runtime_config, "_resolve_uncached", side_effect=self._resolve),
            patch.object(runtime_config.router, "db_for_read", return_value=alias),
        )

    def test_stamp_and_value_follow_the_router(self) -> None:
        stamp, resolve, route = self._patched("replica")
        with stamp, resolve, route as db_for_read:
            self.assertEqual(runtime_config.get_setting(_KEY), "value-from-replica")
            self.assertEqual(runtime_config.get_setting(_KEY), "value-from-replica")
        db_for_read.assert_called_with(OperationalSetting)
        self.assertEqual(self.stamps, ["replica"])
        # Cached under the standby's own stamp: the second read is free.
        self.assertEqual(self.values, ["replica"])

    def test_an_explicit_alias_wins(self) -> None:
        stamp, resolve, route = self._patched("replica")
        with stamp, resolve, route:
            runtime_config.get_setting(_KEY, using="default")
        self.assertEqual(self.stamps, ["default"])
        self.assertEqual(self.values, ["default"])

    def test_a_standby_value_is_not_cached_under_a_primary_stamp(self) -> None:
        stamp, resolve, route = self._patched("default")
        with stamp, resolve, route:
            runtime_config._current_stamp(using="default", now=runtime_config._monotonic())
        stamp, resolve, route = self._patched("replica")
        with stamp, resolve, route:
            runtime_config.get_setting(_KEY)
            runtime_config.get_setting(_KEY)
        self.assertEqual(self.values, ["replica", "replica"])
