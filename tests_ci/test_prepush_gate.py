"""The versioned pre-push gate runs the same fast checks CI and the deploy run."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import yaml
from django.test import SimpleTestCase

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
    monkeypatch.setattr(prepush_gate, "merge_commit_error", lambda _shas: None)
    monkeypatch.setattr(prepush_gate, "base_sync_error", lambda _shas: None)
    monkeypatch.setattr(prepush_gate, "rollback_conflict_error", lambda _shas: None)
    monkeypatch.setattr(prepush_gate, "quality_contract_error", lambda: None)
    monkeypatch.setattr(prepush_gate, "run_checks", lambda _items: ["quality: typecheck"])
    assert prepush_gate.main(stdin=push) == 1
    monkeypatch.setattr(prepush_gate, "run_checks", lambda _items: [])
    assert prepush_gate.main(stdin=push) == 0
    monkeypatch.setattr(prepush_gate, "quality_contract_error", lambda: "missing targets: lint")
    assert prepush_gate.main(stdin=push) == 1


def test_help_prints_usage_and_exits_zero_without_touching_stdin(
    monkeypatch: Any, capsys: Any
) -> None:
    class BlockingStdin:
        def __iter__(self) -> Any:
            raise AssertionError("manual --help must not read stdin")

    monkeypatch.setattr("sys.stdin", BlockingStdin())
    assert prepush_gate.main(argv=["--help"], stdin=None) == 0
    out = capsys.readouterr().out
    assert "usage" in out.lower() and "prepush_gate" in out
    assert prepush_gate.main(argv=["-h"], stdin=None) == 0


def test_manual_mode_gates_head_instead_of_silently_passing_on_empty_stdin(
    monkeypatch: Any, capsys: Any
) -> None:
    import io

    seen: dict[str, Any] = {}

    def fake_git(*arguments: str) -> str:
        if arguments[0] == "rev-parse":
            return SHA
        return ""

    def fake_verify(shas: Any) -> None:
        seen["shas"] = list(shas)
        return None

    monkeypatch.setattr(prepush_gate, "_git", fake_git)
    monkeypatch.setattr(prepush_gate, "verify_pushed_tree", fake_verify)
    for guard in ("merge_commit_error", "base_sync_error", "rollback_conflict_error"):
        monkeypatch.setattr(prepush_gate, guard, lambda _shas: None)
    monkeypatch.setattr(prepush_gate, "run_checks", lambda _items: [])
    monkeypatch.setattr(prepush_gate, "quality_contract_error", lambda: None)
    # Empty piped stdin (e.g. </dev/null): must NOT return 0 without checking.
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert prepush_gate.main(argv=[], stdin=None) == 0
    assert seen["shas"] == [SHA]
    assert "manual run" in capsys.readouterr().err.lower()


def test_manual_mode_never_reads_a_tty_stdin(monkeypatch: Any) -> None:
    class TtyStdin:
        def isatty(self) -> bool:
            return True

        def __iter__(self) -> Any:
            raise AssertionError("manual mode must not block reading a tty stdin")

        def read(self, *args: Any, **kwargs: Any) -> str:
            raise AssertionError("manual mode must not block reading a tty stdin")

        def readline(self, *args: Any, **kwargs: Any) -> str:
            raise AssertionError("manual mode must not block reading a tty stdin")

    seen: dict[str, Any] = {}

    def fake_git(*arguments: str) -> str:
        if arguments[0] == "rev-parse":
            return SHA
        return ""

    monkeypatch.setattr("sys.stdin", TtyStdin())
    monkeypatch.setattr(prepush_gate, "_git", fake_git)

    def fake_verify(shas: Any) -> None:
        seen["shas"] = list(shas)
        return None

    monkeypatch.setattr(prepush_gate, "verify_pushed_tree", fake_verify)
    for guard in ("merge_commit_error", "base_sync_error", "rollback_conflict_error"):
        monkeypatch.setattr(prepush_gate, guard, lambda _shas: None)
    monkeypatch.setattr(prepush_gate, "run_checks", lambda _items: [])
    monkeypatch.setattr(prepush_gate, "quality_contract_error", lambda: None)
    assert prepush_gate.main(argv=[], stdin=None) == 0
    assert seen["shas"] == [SHA]


def test_hook_mode_with_args_reads_stdin_and_behaves_as_before(monkeypatch: Any) -> None:
    import io

    main_line = f"refs/heads/topic {SHA} refs/heads/main {'b' * 40}\n"
    other_line = f"refs/heads/topic {SHA} refs/heads/topic {'b' * 40}\n"
    monkeypatch.setattr(prepush_gate, "verify_pushed_tree", lambda _shas: None)
    for guard in ("merge_commit_error", "base_sync_error", "rollback_conflict_error"):
        monkeypatch.setattr(prepush_gate, guard, lambda _shas: None)
    monkeypatch.setattr(prepush_gate, "quality_contract_error", lambda: None)
    monkeypatch.setattr(prepush_gate, "run_checks", lambda _items: [])
    monkeypatch.setattr("sys.stdin", io.StringIO(main_line))
    assert prepush_gate.main(argv=["origin", "git@github.com:x/y.git"], stdin=None) == 0
    # Non-main pushes still pass through the hook without running checks.
    calls: list[Any] = []
    monkeypatch.setattr("sys.stdin", io.StringIO(other_line))
    monkeypatch.setattr(prepush_gate, "run_checks", lambda items: calls.append(items) or [])
    assert prepush_gate.main(argv=["origin", "git@github.com:x/y.git"], stdin=None) == 0
    assert calls == []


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


# --- Guard 1 (t4312u AC1): no merge commits, rebased on latest origin/main ---


def test_a_merge_commit_on_a_push_to_main_is_rejected() -> None:
    def git(*arguments: str) -> str:
        assert arguments[:3] == ("rev-list", "--parents", "-n")
        sha = arguments[-1]
        if sha == MERGE_SHA:
            return f"{sha} {'c' * 40} {'d' * 40}"
        return f"{sha} {'c' * 40}"

    assert prepush_gate.merge_commit_error([SHA], git=git) is None
    problem = prepush_gate.merge_commit_error([SHA, MERGE_SHA], git=git)
    assert problem is not None and "merge" in problem.lower() and MERGE_SHA[:12] in problem


def test_a_push_to_main_must_contain_the_latest_origin_main() -> None:
    seen: list[tuple[str, ...]] = []

    def git_current(*arguments: str) -> str:
        seen.append(arguments)
        return ""

    assert prepush_gate.base_sync_error([SHA], git=git_current) is None
    # The gate fetches before checking, so the ancestor test cannot pass on a
    # stale remote-tracking branch.
    assert seen[0][:2] == ("fetch", "origin")
    assert ("merge-base", "--is-ancestor", "origin/main", SHA) in seen

    def git_stale(*arguments: str) -> str:
        if arguments[0] == "fetch":
            return ""
        raise subprocess.CalledProcessError(1, list(arguments))

    problem = prepush_gate.base_sync_error([SHA], git=git_stale)
    assert problem is not None and "rebase" in problem.lower()

    def git_offline(*arguments: str) -> str:
        raise subprocess.CalledProcessError(1, list(arguments))

    problem = prepush_gate.base_sync_error([SHA], git=git_offline)
    assert problem is not None and "fetch" in problem.lower()


# --- Guard 3 (t4312u AC3): no silent 48h rollback without Supersedes -------


MERGE_SHA = "e" * 40
OTHER_SHA = "b" * 40
REMOVED_LINE = "  min-width: 0;"
ROLLBACK_DIFF = (
    "diff --git a/core/static/core/css/sheet.css b/core/static/core/css/sheet.css\n"
    "index 1111111..2222222 100644\n"
    "--- a/core/static/core/css/sheet.css\n"
    "+++ b/core/static/core/css/sheet.css\n"
    "@@ -1 +1 @@\n"
    f"-{REMOVED_LINE}\n"
    "+  min-width: 1px;\n"
)


def _rollback_git(
    *,
    message: str = "fix(sheet): adjust the panel rule",
    pickaxe: str = "",
    shallow: str = "false",
    calls: list[tuple[str, ...]] | None = None,
) -> Any:
    def git(*arguments: str) -> str:
        if calls is not None:
            calls.append(arguments)
        if arguments[:2] == ("rev-parse", "--is-shallow-repository"):
            return shallow
        if arguments[:3] == ("log", "--format=%B", "-n"):
            return message
        if arguments[0] == "diff":
            assert arguments[1:3] == ("--unified=0", "origin/main")
            return ROLLBACK_DIFF
        if arguments[0] == "log":
            return pickaxe
        raise AssertionError(f"unexpected git call: {arguments}")

    return git


def test_a_push_reversing_a_recent_line_is_blocked_without_a_trailer() -> None:
    git = _rollback_git(pickaxe=OTHER_SHA)
    problem = prepush_gate.rollback_conflict_error([SHA], git=git)
    assert problem is not None
    assert OTHER_SHA[:12] in problem and "Supersedes" in problem


def test_a_supersedes_trailer_naming_the_reversed_commit_passes() -> None:
    message = f"fix(sheet): redo the panel rule\n\nSupersedes: {OTHER_SHA}"
    git = _rollback_git(message=message, pickaxe=OTHER_SHA)
    assert prepush_gate.rollback_conflict_error([SHA], git=git) is None


def test_lines_only_the_push_itself_touched_do_not_conflict() -> None:
    git = _rollback_git(pickaxe=SHA)
    assert prepush_gate.rollback_conflict_error([SHA], git=git) is None


def test_lines_untouched_in_the_last_48h_do_not_conflict() -> None:
    git = _rollback_git(pickaxe="")
    assert prepush_gate.rollback_conflict_error([SHA], git=git) is None


def test_trivial_removed_lines_never_probe_history() -> None:
    calls: list[tuple[str, ...]] = []

    def git(*arguments: str) -> str:
        calls.append(arguments)
        if arguments[:2] == ("rev-parse", "--is-shallow-repository"):
            return "false"
        if arguments[:3] == ("log", "--format=%B", "-n"):
            return "fix: whitespace"
        if arguments[0] == "diff":
            return "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-\n-  }\n-  );\n-\t\n"
        raise AssertionError(f"unexpected git call: {arguments}")

    assert prepush_gate.rollback_conflict_error([SHA], git=git) is None
    assert not [call for call in calls if call[0] == "log" and "--since" in " ".join(call)]


def test_a_shallow_clone_warns_and_skips_the_rollback_check(capsys: Any) -> None:
    git = _rollback_git(shallow="true", pickaxe=OTHER_SHA)
    assert prepush_gate.rollback_conflict_error([SHA], git=git) is None
    assert "shallow" in capsys.readouterr().err.lower()


def test_history_probe_failures_skip_one_line_and_keep_going() -> None:
    def git(*arguments: str) -> str:
        if arguments[:2] == ("rev-parse", "--is-shallow-repository"):
            return "false"
        if arguments[:3] == ("log", "--format=%B", "-n"):
            return "fix(sheet): adjust the panel rule"
        if arguments[0] == "diff":
            return ROLLBACK_DIFF
        raise subprocess.CalledProcessError(1, list(arguments))

    assert prepush_gate.rollback_conflict_error([SHA], git=git) is None


def test_removed_line_parsing_ignores_diff_headers_and_trivia() -> None:
    assert prepush_gate._removed_lines("") == {}
    parsed = prepush_gate._removed_lines(ROLLBACK_DIFF)
    assert parsed == {"core/static/core/css/sheet.css": [REMOVED_LINE]}
    assert not prepush_gate._is_nontrivial_removed("")
    assert not prepush_gate._is_nontrivial_removed("  };")
    assert prepush_gate._is_nontrivial_removed(REMOVED_LINE)
    assert prepush_gate._supersedes_trailers(f"note\n\nSupersedes: {OTHER_SHA}\n") == [OTHER_SHA]


# --- Guard 2 (t4312u AC2): the fast protected-behaviour suite ---


EXPECTED_OWNER_BEHAVIOUR_LABELS = (
    "content.tests.test_event_art.ArtHeadlineTests",
    "core.tests.test_illustration_assets",
    "core.tests.test_academy_banner.AcademyInlineAllowlistTests",
    "content.tests.test_sitemap_contract",
    "core.tests.test_cohort_robots",
    "courses.tests.test_course_page_partials.CoursePagePartialSourceTests",
    "courses.tests.test_course_page_design.CoursePageSectionSourceTests",
)


def test_the_protected_list_covers_every_standing_owner_decision() -> None:
    assert tuple(prepush_gate.PROTECTED_BEHAVIOUR_TESTS) == EXPECTED_OWNER_BEHAVIOUR_LABELS


def test_every_protected_label_resolves_to_a_real_django_test() -> None:
    import importlib

    for label in prepush_gate.PROTECTED_BEHAVIOUR_TESTS:
        module_name, _, rest = label.partition(".tests.")
        module_name += ".tests." + rest.split(".")[0]
        module = importlib.import_module(module_name)
        target: Any = module
        for attribute in rest.split(".")[1:]:
            target = getattr(target, attribute)
        # A whole module (all its tests) or one test class inside it.
        assert isinstance(target, ModuleType) or (
            isinstance(target, type) and issubclass(target, SimpleTestCase)
        )


def test_every_protected_test_runs_without_a_test_database() -> None:
    """The <10s budget holds only while no protected test needs a test DB.

    Django skips test-DB setup (migrations plus reference-data load) exactly
    when no selected test declares a database, so every class behind a
    protected label must leave ``databases`` empty; otherwise the fast suite
    silently grows to a minute-plus and the gate stops being fast.
    """
    import importlib

    for label in prepush_gate.PROTECTED_BEHAVIOUR_TESTS:
        module_name, _, rest = label.partition(".tests.")
        module_name += ".tests." + rest.split(".")[0]
        module = importlib.import_module(module_name)
        attributes = rest.split(".")[1:]
        if attributes:
            cases = [getattr(module, attributes[0])]
        else:
            cases = [
                obj
                for obj in vars(module).values()
                if isinstance(obj, type)
                and issubclass(obj, SimpleTestCase)
                and obj.__module__ == module.__name__
            ]
            assert cases, f"{label} exposes no test cases"
        for case in cases:
            assert not getattr(case, "databases", set()), (
                f"{label}: {case.__name__} needs a test database"
            )


def test_the_gate_check_runs_the_ci_task_with_the_test_settings() -> None:
    check = prepush_gate.protected_behaviour_check()
    assert check.command == ("uv", "run", "python", "scripts/ci.py", "test-owner-behaviour")
    assert check.name in [item.name for item in prepush_gate.checks()]
    assert check.environment == prepush_gate.DEPLOY_STEP_ENVIRONMENT
    assert check.environment is not None
    assert check.environment["DJANGO_SETTINGS_MODULE"] == "website.settings.test"


def test_the_ci_task_runs_exactly_the_gate_list(monkeypatch: Any) -> None:
    seen: dict[str, Any] = {}

    def fake_run(command: Any, **kwargs: Any) -> None:
        seen["command"] = tuple(command)
        seen["environment"] = kwargs.get("environment")

    monkeypatch.setattr(ci_script, "_run", fake_run)
    assert ci_script._run_test_task("test-owner-behaviour") == 0
    assert seen["command"][:7] == (
        "uv",
        "run",
        "--frozen",
        "python",
        "manage.py",
        "test",
        "--noinput",
    )
    assert list(seen["command"][7:]) == list(prepush_gate.PROTECTED_BEHAVIOUR_TESTS)
    assert "test-owner-behaviour" in ci_script.TASKS


def test_the_deploy_workflow_enforces_the_same_owner_behaviour_task() -> None:
    workflow = yaml.load(
        (ROOT / ".github/workflows/deploy-coolify.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    steps = workflow["jobs"]["test"]["steps"]
    step = next(step for step in steps if step.get("name") == "Owner-behaviour protected tests")
    assert step["run"].split() == ["uv", "run", "python", "scripts/ci.py", "test-owner-behaviour"]


def test_a_failing_guard_blocks_the_push_before_any_check_runs(monkeypatch: Any) -> None:
    push = [f"refs/heads/topic {SHA} refs/heads/main {'b' * 40}"]
    monkeypatch.setattr(prepush_gate, "verify_pushed_tree", lambda _shas: None)
    monkeypatch.setattr(
        prepush_gate, "merge_commit_error", lambda _shas: "merge commit eeeeeeeeeeee"
    )
    monkeypatch.setattr(prepush_gate, "base_sync_error", lambda _shas: None)
    monkeypatch.setattr(prepush_gate, "rollback_conflict_error", lambda _shas: None)
    calls: list[Any] = []
    monkeypatch.setattr(prepush_gate, "run_checks", lambda items: calls.append(items) or [])
    monkeypatch.setattr(prepush_gate, "quality_contract_error", lambda: None)
    assert prepush_gate.main(stdin=push) == 1
    assert calls == []
