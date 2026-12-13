"""Peak-hour hold for scheduled production promotions (intake 731f29f2)."""

from __future__ import annotations

import json
import os
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

import yaml

from deploy import coolify_promote as cp

ROOT = Path(__file__).resolve().parents[2]
SHA_A = "a" * 40
SHA_B = "b" * 40
DIGEST_A = "sha256:" + "1" * 64
DIGEST_B = "sha256:" + "2" * 64
DEFAULT_PEAK = frozenset({18, 19, 1, 2, 3})


def at(hour: int, minute: int = 0, day: int = 13) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def release(certified_at: datetime) -> cp.CertifiedRelease:
    return cp.CertifiedRelease(
        version="20261213-170000-bbbbbbb",
        source_sha=SHA_B,
        image_digest=DIGEST_B,
        image=f"{cp.IMAGE_REPO}@{DIGEST_B}",
        dev_run_id="1",
        certified_at=certified_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


STALE_PROD = {"source_sha": SHA_A, "image_digest": DIGEST_A}


class ParsePeakHoursTests(unittest.TestCase):
    def test_unset_means_default_peak_windows(self) -> None:
        self.assertEqual(cp.parse_peak_hours(None), DEFAULT_PEAK)

    def test_list_and_range_forms_are_equivalent(self) -> None:
        self.assertEqual(cp.parse_peak_hours("18,19,1,2,3"), DEFAULT_PEAK)
        self.assertEqual(cp.parse_peak_hours("18-19,1-3"), DEFAULT_PEAK)
        self.assertEqual(cp.parse_peak_hours(" 18-19 , 1-3 "), DEFAULT_PEAK)

    def test_range_wraps_past_midnight(self) -> None:
        self.assertEqual(cp.parse_peak_hours("22-1"), frozenset({22, 23, 0, 1}))

    def test_empty_or_none_disables_the_hold(self) -> None:
        for value in ("", "none", "NONE", "off", "  "):
            with self.subTest(value=value):
                self.assertEqual(cp.parse_peak_hours(value), frozenset())

    def test_invalid_values_are_refused(self) -> None:
        for value in ("24", "x", "18-25", "0-23", "5-4"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                cp.parse_peak_hours(value)


class PeakDeferralTests(unittest.TestCase):
    def test_scheduled_promotion_holds_inside_each_peak_hour(self) -> None:
        for hour in (18, 19, 1, 2, 3):
            with self.subTest(hour=hour):
                verdict = cp.peak_deferral(scheduled=True, now=at(hour, 7), peak_hours=DEFAULT_PEAK)
                assert verdict is not None
                self.assertEqual(verdict["status"], "deferred_peak_hours")

    def test_hold_names_the_next_off_peak_window(self) -> None:
        evening = cp.peak_deferral(scheduled=True, now=at(18, 37), peak_hours=DEFAULT_PEAK)
        night = cp.peak_deferral(scheduled=True, now=at(1, 7), peak_hours=DEFAULT_PEAK)
        assert evening is not None and night is not None
        self.assertEqual(evening["next_off_peak_at"], "2026-12-13T20:00:00Z")
        self.assertEqual(night["next_off_peak_at"], "2026-12-13T04:00:00Z")

    def test_scheduled_promotion_runs_off_peak(self) -> None:
        for hour in (0, 4, 5, 6, 7, 12, 17, 20, 23):
            with self.subTest(hour=hour):
                self.assertIsNone(
                    cp.peak_deferral(scheduled=True, now=at(hour, 37), peak_hours=DEFAULT_PEAK)
                )

    def test_manual_release_never_holds(self) -> None:
        for hour in range(24):
            with self.subTest(hour=hour):
                self.assertIsNone(
                    cp.peak_deferral(scheduled=False, now=at(hour, 7), peak_hours=DEFAULT_PEAK)
                )

    def test_disabled_hold_never_defers(self) -> None:
        self.assertIsNone(cp.peak_deferral(scheduled=True, now=at(18, 7), peak_hours=frozenset()))


class PromoteProdCliTests(unittest.TestCase):
    """The CLI holds before it fetches releases or touches Coolify."""

    def _run(self, argv: list[str], now: datetime, env: dict[str, str] | None = None) -> tuple:
        fake_dt = mock.Mock(wraps=datetime)
        fake_dt.now.return_value = now
        fake_dt.fromisoformat = datetime.fromisoformat
        with (
            mock.patch.object(cp, "datetime", fake_dt),
            mock.patch.object(cp, "fetch_certified_releases") as fetch,
            mock.patch.object(cp, "promote_prod") as promote,
            mock.patch.object(cp, "CoolifyClient") as client,
            mock.patch.dict("os.environ", env or {}, clear=False),
            mock.patch("builtins.print") as printed,
        ):
            fetch.return_value = [release(now - timedelta(minutes=10))]
            promote.return_value = {"status": "promoted"}
            env_patch = {"COOLIFY_URL": "https://c", "COOLIFY_TOKEN": "t"}
            with mock.patch.dict("os.environ", env_patch):
                rc = cp.main(argv)
        output = json.loads(printed.call_args.args[0])
        return rc, output, fetch, promote, client

    def test_scheduled_run_in_peak_hour_defers_without_touching_production(self) -> None:
        rc, out, fetch, promote, client = self._run(
            ["promote-prod", "--scheduled", "--peak-utc-hours", "18-19,1-3"], at(18, 7)
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out["status"], "deferred_peak_hours")
        fetch.assert_not_called()
        promote.assert_not_called()
        client.assert_not_called()

    def test_scheduled_run_uses_the_default_when_unset(self) -> None:
        with mock.patch.dict("os.environ", {}, clear=False):
            os.environ.pop(cp.PEAK_HOURS_ENV, None)
            rc, out, _fetch, promote, _client = self._run(
                ["promote-prod", "--scheduled"], at(2, 37)
            )
        self.assertEqual(out["status"], "deferred_peak_hours")
        promote.assert_not_called()

    def test_scheduled_run_off_peak_promotes(self) -> None:
        rc, out, fetch, promote, _client = self._run(
            ["promote-prod", "--scheduled", "--peak-utc-hours", "18-19,1-3"], at(20, 7)
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out["status"], "promoted")
        promote.assert_called_once()

    def test_disabled_hold_promotes_in_peak_hour(self) -> None:
        rc, out, _fetch, promote, _client = self._run(
            ["promote-prod", "--scheduled", "--peak-utc-hours", "none"], at(18, 7)
        )
        self.assertEqual(out["status"], "promoted")
        promote.assert_called_once()

    def test_manual_dispatch_promotes_in_peak_hour_even_with_a_bad_variable(self) -> None:
        rc, out, _fetch, promote, _client = self._run(
            ["promote-prod"], at(18, 7), env={cp.PEAK_HOURS_ENV: "not-an-hour"}
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out["status"], "promoted")
        promote.assert_called_once()


class PeakAwareLagTests(unittest.TestCase):
    def test_release_held_through_the_evening_peak_does_not_alert(self) -> None:
        # Certified 17:40; ticks at 18:07..19:37 hold. At 19:37 the wall lag is
        # almost two hours, but only 20 minutes fall outside the peak.
        verdict = cp.check_prod_lag(
            newest_green=release(at(17, 40)),
            prod_health_payload=STALE_PROD,
            now=at(19, 37),
            peak_hours=DEFAULT_PEAK,
        )
        self.assertFalse(verdict["lagging"])
        self.assertEqual(verdict["reason"], "peak_hour_deferral")
        self.assertEqual(verdict["lag_minutes"], 117.0)
        self.assertEqual(verdict["effective_lag_minutes"], 20.0)
        self.assertEqual(verdict["next_off_peak_at"], "2026-12-13T20:00:00Z")

    def test_first_off_peak_tick_failing_still_waits_one_more_tick(self) -> None:
        verdict = cp.check_prod_lag(
            newest_green=release(at(17, 40)),
            prod_health_payload=STALE_PROD,
            now=at(20, 7),
            peak_hours=DEFAULT_PEAK,
        )
        self.assertFalse(verdict["lagging"])
        self.assertEqual(verdict["effective_lag_minutes"], 27.0)

    def test_prod_stuck_past_the_off_peak_window_alerts(self) -> None:
        verdict = cp.check_prod_lag(
            newest_green=release(at(17, 40)),
            prod_health_payload=STALE_PROD,
            now=at(20, 37),
            peak_hours=DEFAULT_PEAK,
        )
        self.assertTrue(verdict["lagging"])
        self.assertEqual(verdict["effective_lag_minutes"], 57.0)

    def test_release_certified_during_night_peak_waits_for_0407(self) -> None:
        verdict = cp.check_prod_lag(
            newest_green=release(at(1, 20)),
            prod_health_payload=STALE_PROD,
            now=at(4, 7),
            peak_hours=DEFAULT_PEAK,
        )
        self.assertFalse(verdict["lagging"])
        self.assertEqual(verdict["effective_lag_minutes"], 7.0)

    def test_lag_built_up_before_the_peak_still_alerts_during_it(self) -> None:
        verdict = cp.check_prod_lag(
            newest_green=release(at(16, 30)),
            prod_health_payload=STALE_PROD,
            now=at(18, 37),
            peak_hours=DEFAULT_PEAK,
        )
        self.assertTrue(verdict["lagging"])
        self.assertEqual(verdict["effective_lag_minutes"], 90.0)

    def test_without_peak_hours_the_wall_clock_lag_counts(self) -> None:
        verdict = cp.check_prod_lag(
            newest_green=release(at(17, 40)),
            prod_health_payload=STALE_PROD,
            now=at(19, 37),
        )
        self.assertTrue(verdict["lagging"])
        self.assertEqual(verdict["effective_lag_minutes"], verdict["lag_minutes"])

    def test_in_sync_and_pinned_are_unchanged(self) -> None:
        rel = release(at(17, 40))
        synced = cp.check_prod_lag(
            newest_green=rel,
            prod_health_payload={"source_sha": SHA_B, "image_digest": DIGEST_B},
            now=at(21),
            peak_hours=DEFAULT_PEAK,
        )
        self.assertEqual(synced["reason"], "in_sync")
        pinned = cp.check_prod_lag(
            newest_green=rel,
            prod_health_payload=STALE_PROD,
            pin_version="20261213-120000-aaaaaaa",
            now=at(23),
            peak_hours=DEFAULT_PEAK,
        )
        self.assertEqual(pinned["reason"], "pinned")

    def test_peak_overlap_spans_days(self) -> None:
        seconds = cp.peak_overlap_seconds(at(17, 0), at(17, 0, day=14), DEFAULT_PEAK)
        self.assertEqual(seconds, 5 * 3600)


class WorkflowWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        text = (ROOT / ".github/workflows/deploy-coolify-prod.yml").read_text(encoding="utf-8")
        self.prod = yaml.load(text, Loader=yaml.BaseLoader)

    def _step(self, job: str, name_prefix: str) -> dict:
        steps = self.prod["jobs"][job]["steps"]
        return next(s for s in steps if s.get("name", "").startswith(name_prefix))

    def test_promotion_holds_only_for_scheduled_runs(self) -> None:
        step = self._step("promote", "Promote exact certified")
        self.assertEqual(
            step["env"]["SCHEDULED_PROMOTION"],
            "${{ github.event_name == 'schedule' || inputs.scheduled == true }}",
        )
        self.assertIn('if [[ "${SCHEDULED_PROMOTION:-false}" == "true" ]]', step["run"])
        self.assertIn("extra_args+=(--scheduled)", step["run"])
        # The manual default stays scheduled=false, so a dispatch promotes at once.
        inputs = self.prod["on"]["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["scheduled"]["default"], "false")

    def test_peak_hours_variable_defaults_in_promote_and_lag_guard(self) -> None:
        expected = "${{ vars.PROD_PROMOTE_PEAK_UTC_HOURS || '18-19,1-3' }}"
        promote = self._step("promote", "Promote exact certified")
        guard = self._step("lag-guard", "Check production lag")
        self.assertEqual(promote["env"][cp.PEAK_HOURS_ENV], expected)
        self.assertEqual(guard["env"][cp.PEAK_HOURS_ENV], expected)
        self.assertEqual(cp.parse_peak_hours(cp.DEFAULT_PEAK_UTC_HOURS), DEFAULT_PEAK)

    def test_deferred_run_triggers_no_edge_refresh(self) -> None:
        # The deferral exits 0 before writing --selected-output, so edge-refresh
        # (promoted, or failed with a selected release) does not run.
        refresh_if = self.prod["jobs"]["edge-refresh"]["if"]
        self.assertIn("needs.promote.outputs.status == 'promoted'", refresh_if)
        self.assertIn("needs.promote.result == 'failure'", refresh_if)


if __name__ == "__main__":
    unittest.main()
