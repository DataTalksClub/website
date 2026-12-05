"""The CMP history reconciliation entry point.

Planning is the default and writes nothing but an optional manifest; an apply
needs ``--apply`` and the reviewed manifest, and a deployed run still goes
through the shared target selector's production opt-in.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest

import scripts.prod
from accounts.models import CmpLearnerClaim
from courses.services.cmp_learner_history_import import CmpHistoryImportError
from scripts.prod import import_cmp_history_reconciliation as command
from scripts.prod.target import TargetRefused, resolve_target
from scripts.tests.test_prod_write_target import SYNTHETIC_DEPLOYED_ENVIRONMENT

PREVIOUS = Path(".tmp/previous.db")
FINAL = Path(".tmp/final.db")
SNAPSHOTS = ["--old-source", str(PREVIOUS), "--new-source", str(FINAL)]
LOCAL = ["--database", ".tmp/target.sqlite3", *SNAPSHOTS]
SERVICE = "courses.services.cmp_history_reconciliation"


def _parse(*arguments: str):
    return command._parser().parse_args(
        ("--database", ".tmp/target.sqlite3", *SNAPSHOTS, *arguments)
    )


def test_planning_is_the_default() -> None:
    args = _parse()

    assert args.apply is False
    assert args.manifest is None
    assert (command.SYNC_MODEL, command.BOOTSTRAPS_EMPTY_DATABASE) == ("one-time", False)


def test_apply_requires_the_reviewed_manifest() -> None:
    with pytest.raises(SystemExit) as stop:
        command.main([*LOCAL, "--apply"])

    assert stop.value.code == 2


def test_an_apply_takes_its_tables_from_the_manifest() -> None:
    with pytest.raises(SystemExit) as stop:
        command.main(
            [*LOCAL, "--manifest", ".tmp/plan.json", "--table", "courses_answer", "--apply"]
        )

    assert stop.value.code == 2


def test_a_deployed_apply_needs_the_official_production_opt_in() -> None:
    """The shared target selector owns this rule; the entry point inherits it."""

    args = command._parser().parse_args(
        ["--deployment-target", "website-production", *SNAPSHOTS, "--apply"]
    )
    with pytest.raises(TargetRefused) as refusal:
        resolve_target(args, SYNTHETIC_DEPLOYED_ENVIRONMENT)

    assert "--allow-production-write website-production" in str(refusal.value)


def test_the_entry_point_stays_a_typed_operator_command() -> None:
    assert "import_cmp_history_reconciliation" in scripts.prod.SCRIPT_COMMAND_EXCLUSIONS
    assert "import_cmp_history_reconciliation_plan" not in scripts.prod.SCRIPT_COMMAND_EXCLUSIONS


def test_main_plans_and_prints_only_the_summary(capsys: pytest.CaptureFixture[str]) -> None:
    summary = {"applied": False, "ready": True, "tables": []}
    plan = mock.Mock()
    plan.summary.return_value = summary
    with (
        mock.patch.object(command, "configure_target"),
        mock.patch(f"{SERVICE}.plan_reconciliation", return_value=(plan, b"\x01")) as run,
        mock.patch(f"{SERVICE}.write_manifest") as write,
        mock.patch(f"{SERVICE}.apply_reconciliation") as apply,
        mock.patch.object(CmpLearnerClaim, "objects") as objects,
    ):
        objects.values_list.return_value = [(7, 11)]
        assert command.main(LOCAL) == 0

    assert run.call_args.kwargs == {
        "old_source": PREVIOUS,
        "new_source": FINAL,
        "user_claims": {7: 11},
        "tables": None,
        "family_slug_overrides": command.FAMILY_SLUG_OVERRIDES,
        "cohort_slug_overrides": command.COHORT_SLUG_OVERRIDES,
    }
    write.assert_not_called()
    apply.assert_not_called()
    assert json.loads(capsys.readouterr().out) == summary


def test_main_writes_a_manifest_only_when_asked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    summary = {"applied": False, "ready": True, "tables": []}
    plan = mock.Mock()
    plan.summary.return_value = summary
    manifest = tmp_path / "plan.json"
    with (
        mock.patch.object(command, "configure_target"),
        mock.patch(f"{SERVICE}.plan_reconciliation", return_value=(plan, b"\x01")),
        mock.patch(f"{SERVICE}.write_manifest") as write,
        mock.patch(f"{SERVICE}.apply_reconciliation") as apply,
        mock.patch.object(CmpLearnerClaim, "objects") as objects,
    ):
        objects.values_list.return_value = []
        assert command.main([*LOCAL, "--manifest", str(manifest)]) == 0

    write.assert_called_once_with(plan, b"\x01", manifest)
    apply.assert_not_called()
    assert json.loads(capsys.readouterr().out) == summary


def test_main_applies_the_named_manifest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    summary = {"applied": True, "applied_rows_total": 3, "tables": []}
    applied = mock.Mock()
    applied.summary.return_value = summary
    manifest = tmp_path / "plan.json"
    with (
        mock.patch.object(command, "configure_target"),
        mock.patch(f"{SERVICE}.apply_reconciliation", return_value=applied) as run,
        mock.patch(f"{SERVICE}.plan_reconciliation") as plan,
        mock.patch(f"{SERVICE}.write_manifest") as write,
        mock.patch.object(CmpLearnerClaim, "objects") as objects,
    ):
        objects.values_list.return_value = []
        assert command.main([*LOCAL, "--manifest", str(manifest), "--apply"]) == 0

    assert run.call_args.kwargs == {
        "old_source": PREVIOUS,
        "new_source": FINAL,
        "manifest_path": manifest,
        "user_claims": {},
        "family_slug_overrides": command.FAMILY_SLUG_OVERRIDES,
        "cohort_slug_overrides": command.COHORT_SLUG_OVERRIDES,
    }
    plan.assert_not_called()
    write.assert_not_called()
    assert json.loads(capsys.readouterr().out) == summary


def test_a_refusal_prints_its_code_and_exits_nonzero(capsys: pytest.CaptureFixture[str]) -> None:
    with (
        mock.patch.object(command, "configure_target"),
        mock.patch(
            f"{SERVICE}.plan_reconciliation",
            side_effect=CmpHistoryImportError("source-changed-since-plan"),
        ),
        mock.patch.object(CmpLearnerClaim, "objects") as objects,
    ):
        objects.values_list.return_value = []
        assert command.main(LOCAL) == 1

    assert json.loads(capsys.readouterr().out) == {
        "error": "CmpHistoryImportError:source-changed-since-plan"
    }
