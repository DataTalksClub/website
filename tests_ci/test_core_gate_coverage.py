"""Verify the Core CI gate manifest and prove zero test coverage is dropped (AC6, AC7, AC13)."""

from __future__ import annotations

import ast
import importlib
from pathlib import Path
from typing import Any

import yaml

from ci.core_test_gate import (
    CORE_DJANGO_TEST_MODULES,
    CORE_GATE_QUALIFICATION_RULE,
    CORE_PLAYWRIGHT_EXPECTED_NODES,
    CORE_PLAYWRIGHT_MARKER,
    CORE_POSTGRES_TEST_MODULES,
    CORE_PYTEST_CONTRACT_MODULES,
    REQUIRED_SQL_CACHE_BUDGET_MODULES,
    discover_sql_cache_budget_modules,
    select_core_django_modules,
)

ROOT = Path(__file__).resolve().parents[1]

#: Standalone remote live-mutation E2E suite (runs against a remote target, never local CI).
REMOTE_E2E_PREFIX = "e2e/"


def _load_yaml(path: Path) -> dict[str, Any]:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_core_gate_qualification_rule_and_manifests_are_non_empty_and_unique() -> None:
    assert len(CORE_GATE_QUALIFICATION_RULE) > 40
    assert len(CORE_DJANGO_TEST_MODULES) >= 15
    assert len(CORE_DJANGO_TEST_MODULES) == len(set(CORE_DJANGO_TEST_MODULES))
    assert len(CORE_POSTGRES_TEST_MODULES) >= 2
    assert len(CORE_POSTGRES_TEST_MODULES) == len(set(CORE_POSTGRES_TEST_MODULES))
    assert len(CORE_PYTEST_CONTRACT_MODULES) >= 4
    assert len(CORE_PYTEST_CONTRACT_MODULES) == len(set(CORE_PYTEST_CONTRACT_MODULES))


def test_every_core_django_and_postgres_module_exists_on_disk() -> None:
    for dotted in (*CORE_DJANGO_TEST_MODULES, *CORE_POSTGRES_TEST_MODULES):
        module = importlib.import_module(dotted)
        assert getattr(module, "__file__", None), f"{dotted} has no __file__"


def test_every_core_pytest_contract_file_exists() -> None:
    for rel_path in CORE_PYTEST_CONTRACT_MODULES:
        assert (ROOT / rel_path).is_file(), f"missing contract test {rel_path}"


def test_core_playwright_marker_is_registered_and_selects_minimal_journeys() -> None:
    assert CORE_PLAYWRIGHT_MARKER == "core_gate"
    assert len(CORE_PLAYWRIGHT_EXPECTED_NODES) == 4
    pyproject_text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"core_gate:' in pyproject_text
    journeys_file = (ROOT / "playwright_tests/test_core_user_journeys.py").read_text(
        encoding="utf-8"
    )
    assert "pytest.mark.core_gate" in journeys_file
    assert "def test_course_registration_with_email_confirm_journey(" in journeys_file
    assert "def test_sign_in_journey(" in journeys_file
    assert "def test_view_course_page_journey(" in journeys_file
    hw_file = (ROOT / "playwright_tests/test_homework_steps.py").read_text(encoding="utf-8")
    assert "@pytest.mark.core_gate" in hw_file


def test_zero_dropped_coverage_between_core_gate_and_scheduled_heavy_suite() -> None:
    """Every test either gates in deploy-coolify.yml or runs in scheduled-heavy.yml."""

    heavy = _load_yaml(ROOT / ".github/workflows/scheduled-heavy.yml")
    jobs = heavy["jobs"]

    # 1. Full Django suite runs sharded across all discovered Django tests (no subset filter),
    # plus migrations, factories, PostgreSQL regression, and quality/seal contracts.
    django_runs = "\n".join(
        step.get("run", "") for step in jobs["django-full"]["steps"] if isinstance(step, dict)
    )
    assert "manage.py test" in django_runs
    assert "TEST_SHARD_COUNT" in jobs["django-full"]["env"]

    # 2. Full Playwright suite runs EVERY local browser test (including unmarked local
    # smoke tests), excluding only explicit remote/live opt-in markers.
    pw_runs = "\n".join(
        step.get("run", "") for step in jobs["playwright-full"]["steps"] if isinstance(step, dict)
    )
    assert "playwright_tests" in pw_runs
    assert (
        "not remote_readonly and not remote_mutation and not live_email and not live_provider"
        in pw_runs
    )
    assert len(list((ROOT / "playwright_tests").glob("test_*.py"))) >= 20

    # 3. Quality, seal/adoption contracts, factories, migrations, screenshots,
    # container smoke, and legacy-scheduled failure forwarding all run in heavy.
    assert "quality-and-contracts" in jobs
    quality_runs = "\n".join(
        step.get("run", "")
        for step in jobs["quality-and-contracts"]["steps"]
        if isinstance(step, dict)
    )
    quality_commands = [line.strip() for line in quality_runs.splitlines()]
    assert quality_commands.count("uv run python -m ci.quality_contract --repository .") == 1
    assert "uv run python scripts/ci.py verification-quality" not in quality_commands
    assert "scripts/reseal_contracts.py --check" in quality_runs
    assert "core.tests.test_deployment_workflow" in quality_runs
    assert "core.tests.test_course_platform_adoption" in quality_runs
    factory_migration_runs = "\n".join(
        step.get("run", "") for step in jobs["factories-and-migrations"]["steps"]
    )
    assert "scripts/ci.py test-factories" in factory_migration_runs
    assert "scripts/ci.py test-migrations" in factory_migration_runs
    orchestration_runs = "\n".join(
        step.get("run", "") for step in jobs["orchestration-and-cli"]["steps"]
    )
    assert "ci/install_playwright_chromium.sh" in orchestration_runs
    assert "ci/tests tests_ci scripts/tests test_support/tests" in orchestration_runs
    assert "dtc_cli/tests" in orchestration_runs
    assert "screenshots" in jobs
    shots_runs = "\n".join(
        step.get("run", "") for step in jobs["screenshots"]["steps"] if isinstance(step, dict)
    )
    assert "ci.screenshot_runtime" in shots_runs
    assert "container-smoke" in jobs
    assert "legacy-regression-alert" in jobs
    assert "notify" in jobs


def test_scheduled_heavy_contract_jobs_are_bounded_and_report_failures() -> None:
    jobs = _load_yaml(ROOT / ".github/workflows/scheduled-heavy.yml")["jobs"]
    notify = jobs["notify"]
    alert_step = next(step for step in notify["steps"] if "run" in step)
    for job_id, result_var in (
        ("quality-and-contracts", "RES_QUALITY"),
        ("factories-and-migrations", "RES_FACTORY_MIGRATION"),
        ("orchestration-and-cli", "RES_ORCHESTRATION_CLI"),
    ):
        job = jobs[job_id]
        assert job["needs"] == "change-gate"
        assert job["if"] == jobs["django-full"]["if"]
        assert 0 < int(job["timeout-minutes"]) <= 35
        assert job_id in notify["needs"]
        assert alert_step["env"][result_var] == f"${{{{ needs.{job_id}.result }}}}"
        assert (
            f'[[ "${result_var}" == "failure" || "${result_var}" == "cancelled" ]]'
            f' && failed+=(--failed-job "{job_id}")'
        ) in alert_step["run"]


def test_scheduled_heavy_drill_stays_green_and_routes_to_ops_only() -> None:
    """Deliberate failure drills must never fail the workflow run (which emails personal Gmail)."""

    heavy = _load_yaml(ROOT / ".github/workflows/scheduled-heavy.yml")
    assert "[DRILL" in str(heavy.get("run-name", ""))

    jobs = heavy["jobs"]
    drill_job = jobs["failure-drill"]
    assert "drill_failed" in (drill_job.get("outputs") or {})
    simulate_steps = [
        step
        for step in drill_job["steps"]
        if isinstance(step, dict) and step.get("id") == "simulate"
    ]
    assert len(simulate_steps) == 1
    assert simulate_steps[0].get("continue-on-error") in (True, "true")

    # Change gate skips prod-lag check on drills and ignores [DRILL runs when finding prev_sha.
    gate_steps = jobs["change-gate"]["steps"]
    lag_steps = [
        step for step in gate_steps if isinstance(step, dict) and "check-lag" in step.get("run", "")
    ]
    assert len(lag_steps) == 1
    assert "deliberate_failure_drill != true" in str(lag_steps[0].get("if", ""))
    gate_runs = "\n".join(step.get("run", "") for step in gate_steps if isinstance(step, dict))
    assert "[DRILL" in gate_runs

    # Notify reads drill_failed output and passes --drill to ci.heavy_failure_alert.
    notify_steps = jobs["notify"]["steps"]
    notify_runs = "\n".join(step.get("run", "") for step in notify_steps if isinstance(step, dict))
    assert "DRILL_FAILED" in notify_runs
    assert "--drill" in notify_runs


def _is_package_reachable_by_django_discover(rel_posix: str) -> bool:
    """True when unittest/DiscoverRunner walks down to ``rel_posix`` and finds TestCase classes."""

    parts = Path(rel_posix).parts
    # Every ancestor directory must be a Python package (__init__.py) for unittest discovery.
    cur = ROOT
    for part in parts[:-1]:
        cur = cur / part
        if not (cur / "__init__.py").is_file():
            return False
    tree = ast.parse((ROOT / rel_posix).read_text(encoding="utf-8"), filename=rel_posix)
    return any(isinstance(node, ast.ClassDef) and node.bases for node in tree.body)


def test_every_repository_test_file_is_executed_by_gate_or_scheduled_heavy() -> None:
    """Walk disk test_*.py files and prove zero test files are silently unexecuted."""

    heavy_text = (ROOT / ".github/workflows/scheduled-heavy.yml").read_text(encoding="utf-8")
    explicit_pytest_dirs = (
        "ci/tests/",
        "tests_ci/",
        "scripts/tests/",
        "test_support/tests/",
        "event_qna/tests/",
        "event_registrants/tests/",
        "playwright_tests/",
    )

    uncovered: list[str] = []
    for path in sorted(ROOT.rglob("test_*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if "/.venv/" in f"/{rel}" or rel.startswith(
            (".tmp/", ".local/", ".agents/", "website/settings/", REMOTE_E2E_PREFIX)
        ):
            continue
        if rel.startswith("dtc_cli/tests/"):
            if "--project dtc_cli" not in heavy_text:
                uncovered.append(rel)
            continue
        if rel.startswith(explicit_pytest_dirs):
            continue
        if rel in heavy_text:
            continue
        if _is_package_reachable_by_django_discover(rel):
            continue
        uncovered.append(rel)

    assert not uncovered, (
        f"Test files neither discovered by manage.py test nor run by pytest: {uncovered}"
    )


def test_required_sql_cache_budget_modules_are_always_in_core_gate() -> None:
    expected = {
        "core.tests.test_lesson_render_costs",
        "core.tests.test_shared_public_cache",
        "core.tests.test_tour",
        "courses.tests.test_course_leaderboard_score_breakdown",
        "courses.tests.test_registration_post_latency",
        "courses.tests.test_signed_in_shared_cache_home",
    }
    assert expected.issubset(set(REQUIRED_SQL_CACHE_BUDGET_MODULES))
    assert expected.issubset(set(CORE_DJANGO_TEST_MODULES))


def test_sql_cache_budget_selector_runs_touched_and_shared_budget_modules() -> None:
    discovered = discover_sql_cache_budget_modules(ROOT)
    assert len(discovered) >= 50
    for dotted in REQUIRED_SQL_CACHE_BUDGET_MODULES:
        assert dotted in discovered

    # Docs-only and CI-only edits keep the lean baseline core gate.
    assert select_core_django_modules(["_docs/PROCESS.md"], root=ROOT) == CORE_DJANGO_TEST_MODULES
    assert (
        select_core_django_modules(
            ["ci/core_test_gate.py", "tests_ci/test_core_gate_coverage.py"], root=ROOT
        )
        == CORE_DJANGO_TEST_MODULES
    )

    # Touching an app selects that app's SQL/cache budget modules (and downstream apps').
    slack_selected = set(select_core_django_modules(["slack_access/views.py"], root=ROOT))
    assert "slack_access.tests.test_slack_speed" in slack_selected
    assert "slack_access.tests.test_vouch_redeem_speed" in slack_selected

    courses_selected = set(
        select_core_django_modules(["courses/views/module_homework.py"], root=ROOT)
    )
    assert "courses.tests.test_module_homework" in courses_selected
    assert "courses.tests.test_project_import_costs" in courses_selected

    # Touching shared caching/runtime selects all discovered SQL/cache budget modules.
    shared_selected = set(select_core_django_modules(["core/page_cache.py"], root=ROOT))
    assert set(discovered).issubset(shared_selected)

    # Touching a single budget test file directly adds only that budget test module.
    direct_test = select_core_django_modules(["slack_access/tests/test_slack_speed.py"], root=ROOT)
    assert direct_test == (*CORE_DJANGO_TEST_MODULES, "slack_access.tests.test_slack_speed")


def test_deploy_coolify_core_django_passes_push_shas_to_budget_selector() -> None:
    coolify = _load_yaml(ROOT / ".github/workflows/deploy-coolify.yml")
    core_django = coolify["jobs"]["core-django"]
    steps = [step for step in core_django["steps"] if isinstance(step, dict)]
    checkout = next(
        step for step in steps if str(step.get("uses", "")).startswith("actions/checkout@")
    )
    assert int((checkout.get("with") or {}).get("fetch-depth", 1)) >= 2

    run_text = "\n".join(step.get("run", "") for step in steps)
    assert "ci.core_test_gate --django-modules" in run_text
    assert "--base-sha" in run_text
    assert "--head-sha" in run_text
