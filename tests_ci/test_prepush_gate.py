"""The versioned pre-push gate runs the same fast checks CI and the deploy run."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import yaml

from scripts import ci as ci_script
from scripts import install_git_hooks, prepush_gate

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40


def test_gate_tasks_are_real_quality_tasks() -> None:
    assert set(prepush_gate.CI_TASKS) <= set(ci_script.QUALITY_TASKS)
    # The checks that failed on main: ruff (E501), mypy (union-attr), migrations, check.
    assert {"lint", "typecheck", "migrations-check", "django-check"} <= set(prepush_gate.CI_TASKS)


def test_gate_runs_the_deploy_lint_and_django_step_verbatim() -> None:
    workflow = yaml.load(
        (ROOT / ".github/workflows/deploy-coolify.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    step = next(
        step
        for step in workflow["jobs"]["test"]["steps"]
        if step.get("name") == "Lint and Django checks"
    )
    commands = [tuple(line.split()) for line in step["run"].splitlines() if line.strip()]
    assert commands == list(prepush_gate.DEPLOY_STEP_COMMANDS)
    env = workflow["jobs"]["test"]["env"]
    for key, value in prepush_gate.DEPLOY_STEP_ENVIRONMENT.items():
        assert env[key] == value


def test_only_pushes_that_move_main_are_gated() -> None:
    main = f"refs/heads/topic {SHA} refs/heads/main {'b' * 40}"
    other = f"refs/heads/topic {SHA} refs/heads/topic {'b' * 40}"
    delete = f"(delete) {'0' * 40} refs/heads/main {'b' * 40}"
    assert prepush_gate.pushes_to_main([main, other, delete]) == [SHA]
    assert prepush_gate.pushes_to_main([other, delete]) == []
    assert prepush_gate.main(stdin=[other]) == 0


def test_a_push_of_something_other_than_head_is_blocked() -> None:
    def git(*arguments: str) -> str:
        return "c" * 40 if arguments[0] == "rev-parse" else ""

    assert "HEAD is" in (prepush_gate.verify_pushed_tree([SHA], git=git) or "")
    assert prepush_gate.verify_pushed_tree(["c" * 40], git=git) is None


def test_a_dirty_tracked_tree_is_blocked() -> None:
    def git(*arguments: str) -> str:
        return "c" * 40 if arguments[0] == "rev-parse" else " M core/x.py"

    assert "uncommitted" in (prepush_gate.verify_pushed_tree(["c" * 40], git=git) or "")


def test_every_check_runs_and_failures_are_all_reported() -> None:
    seen: list[tuple[str, ...]] = []

    def runner(command: tuple[str, ...], **_: Any) -> subprocess.CompletedProcess[bytes]:
        seen.append(command)
        code = 1 if "typecheck" in command or "ruff" in command else 0
        return subprocess.CompletedProcess(command, code)

    failed = prepush_gate.run_checks(prepush_gate.checks(), runner=runner, environment={})

    assert len(seen) == len(prepush_gate.checks())
    assert failed == ["deploy step: ruff check .", "quality: typecheck"]


def test_main_blocks_on_a_failed_check_and_passes_when_green(monkeypatch: Any) -> None:
    push = [f"refs/heads/main {SHA} refs/heads/main {'b' * 40}"]
    monkeypatch.setattr(prepush_gate, "verify_pushed_tree", lambda _shas: None)
    monkeypatch.setattr(prepush_gate, "quality_contract_error", lambda: None)
    monkeypatch.setattr(prepush_gate, "run_checks", lambda _items: ["quality: typecheck"])
    assert prepush_gate.main(stdin=push) == 1
    monkeypatch.setattr(prepush_gate, "run_checks", lambda _items: [])
    assert prepush_gate.main(stdin=push) == 0
    monkeypatch.setattr(prepush_gate, "quality_contract_error", lambda: "missing targets: lint")
    assert prepush_gate.main(stdin=push) == 1


def test_the_real_quality_contract_loads() -> None:
    assert prepush_gate.quality_contract_error() is None


def test_the_hook_is_versioned_executable_and_calls_the_gate() -> None:
    hook = ROOT / "scripts" / "githooks" / "pre-push"
    assert os.access(hook, os.X_OK)
    text = hook.read_text(encoding="utf-8")
    assert "scripts.prepush_gate" in text
    assert "--no-verify" in text  # the bypass is named so agents know it is forbidden


def test_installer_points_git_at_the_versioned_hooks(tmp_path: Path) -> None:
    (tmp_path / "scripts" / "githooks").mkdir(parents=True)
    (tmp_path / "scripts" / "githooks" / "pre-push").write_text("#!/bin/sh\n")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)

    install_git_hooks.install(tmp_path)

    configured = subprocess.run(
        ["git", "config", "core.hooksPath"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert configured == "scripts/githooks"
    assert os.access(tmp_path / "scripts" / "githooks" / "pre-push", os.X_OK)


def test_setup_installs_the_hook_and_agents_document_it() -> None:
    assert "install_git_hooks.py" in (ROOT / "scripts/ci.py").read_text(encoding="utf-8")
    agent_notes = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "pre-push gate" in agent_notes.lower() and "install-git-hooks" in agent_notes
