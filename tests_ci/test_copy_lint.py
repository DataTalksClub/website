"""The copy lint is one script, and every path a push to ``main`` takes runs it.

Until 12 Dec 2026 the lint lived only inside ``copy-lint.yml``, which gates
nothing, so a privacy-page rewrite reached ``main`` red (intake 5e31c40e).
These tests keep the lint in the pre-push gate and in the deploy workflow's
``test`` job, and keep its legal-page allowance to one statutory phrase.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from ci import quality_contract
from ci.core_test_gate import CORE_PYTEST_CONTRACT_MODULES
from scripts import ci as ci_script
from scripts import copy_lint, prepush_gate

ROOT = Path(__file__).resolve().parents[1]

#: GDPR Art. 6(1)(b): the term a legal page has to be able to name.
STATUTORY_BASIS = (
    "Legal basis: performance of a contract or of steps you requested (Art. 6(1)(b) GDPR)."
)


def _workflow(name: str) -> dict[str, Any]:
    text = (ROOT / ".github/workflows" / name).read_text(encoding="utf-8")
    return yaml.load(text, Loader=yaml.BaseLoader)


def _step(job: dict[str, Any], name: str) -> dict[str, Any]:
    return next(step for step in job["steps"] if step.get("name") == name)


def _template(root: Path, relative: str, body: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"<p>{body}</p>", encoding="utf-8")
    return path


# --- extraction -----------------------------------------------------------------


def test_extract_keeps_body_copy_and_skips_headings_code_and_short_labels() -> None:
    source = """
      <h2>Carry the heading, which is skipped</h2>
      <p>The panel carries the setting to the page for you.</p>
      <script>var message = "carry the script";</script>
      <p>Two words</p>
    """

    assert copy_lint.extract(source) == ["The panel carries the setting to the page for you."]


def test_include_arguments_are_extracted_as_copy() -> None:
    source = '{% include "core/_callout.html" with message="Read the guide to get started" %}'

    assert copy_lint.extract(source) == ["Read the guide to get started"]


def test_an_allowed_paragraph_is_dropped_and_only_that_paragraph() -> None:
    allowed, rest = copy_lint.ALLOWED[0], copy_lint.ALLOWED[0] + " and more"

    assert copy_lint.extract(f"<p>{allowed}</p><p>{rest}</p>") == [rest]


# --- the legal-page allowance ----------------------------------------------------


def test_a_legal_page_may_name_the_statutory_term(tmp_path: Path) -> None:
    legal = _template(tmp_path, "templates/public/legal/privacy.html", STATUTORY_BASIS)

    paragraphs = copy_lint.template_paragraphs(legal, root=tmp_path)

    assert paragraphs == [
        STATUTORY_BASIS.replace("performance of a contract", "performance of a X")
    ]


def test_the_same_term_on_any_other_page_is_left_for_stylint_to_flag(tmp_path: Path) -> None:
    page = _template(tmp_path, "templates/core/home.html", STATUTORY_BASIS)

    assert copy_lint.template_paragraphs(page, root=tmp_path) == [STATUTORY_BASIS]


def test_only_the_statutory_phrase_is_allowed_on_a_legal_page(tmp_path: Path) -> None:
    body = "The contract between the schema and the API names the settings."
    legal = _template(tmp_path, "templates/public/legal/terms.html", body)

    assert copy_lint.template_paragraphs(legal, root=tmp_path) == [body]


def test_the_allowance_is_one_exact_phrase() -> None:
    patterns = [pattern.pattern for pattern, _ in copy_lint.LEGAL_TERMS]

    assert patterns == [r"\bperformance of a contract\b"]
    assert copy_lint.LEGAL_PAGES == "templates/public/legal/"


# --- the extract directory -------------------------------------------------------


def test_extracts_from_an_earlier_run_do_not_linger(tmp_path: Path) -> None:
    output = tmp_path / ".tmp/copy-lint"
    output.mkdir(parents=True)
    (output / "templates__gone.md").write_text("stale", encoding="utf-8")
    root = tmp_path / "repo"
    _template(root, "templates/public/page.html", "We send you a short notice with a link.")

    assert copy_lint.write_extracts(root, output) == 1

    written = sorted(path.name for path in output.iterdir())
    assert written == ["templates__public__page.md"]


def test_finding_no_copy_at_all_fails_instead_of_passing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setattr(copy_lint, "PROJECT_ROOT", root)

    def no_stylint(_output: Path) -> int:
        raise AssertionError("an empty extract must not reach stylint")

    monkeypatch.setattr(copy_lint, "check", no_stylint)

    assert copy_lint.main() == 1


def test_every_tag_but_the_enforced_three_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    commands: list[tuple[str, ...]] = []

    def listed(command: tuple[str, ...], **_: Any) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(
            command, 0, stdout="lead-in\nbanned-word\nsemicolon\nbanned-opener\n"
        )

    monkeypatch.setattr(copy_lint.subprocess, "run", listed)

    assert copy_lint.ignored_tags() == "lead-in,semicolon"
    assert commands == [(*copy_lint.STYLINT, "--list-tags")]


# --- where the lint runs ---------------------------------------------------------


def test_the_pre_push_gate_and_the_deploy_job_run_the_same_copy_lint_task() -> None:
    assert "copy-lint" in prepush_gate.CI_TASKS
    assert "copy-lint" in ci_script.QUALITY_TASKS
    assert "copy-lint" in ci_script.TASKS

    workflow = _workflow("deploy-coolify.yml")

    assert _step(workflow["jobs"]["test"], "Copy lint")["run"].split() == [
        "uv",
        "run",
        "python",
        "scripts/ci.py",
        "copy-lint",
    ]
    # A template that fails the lint is not certified, however it reached main.
    assert "test" in workflow["jobs"]["certify-release"]["needs"]


def test_copy_lint_yml_runs_the_script_and_keeps_no_copy_of_it() -> None:
    text = (ROOT / ".github/workflows/copy-lint.yml").read_text(encoding="utf-8")
    workflow = yaml.load(text, Loader=yaml.BaseLoader)

    assert (
        "python -m scripts.copy_lint"
        in _step(workflow["jobs"]["banned-words"], "Check banned words, phrases and openers")["run"]
    )
    assert "HTMLParser" not in text
    assert "STYLINT_REF" not in text
    for trigger in ("push", "pull_request"):
        assert "scripts/copy_lint.py" in workflow["on"][trigger]["paths"]


def test_copy_lint_stays_out_of_the_versioned_release_contract() -> None:
    """Promotion and rollback apply that contract to older checkouts, which have no copy lint."""

    assert "copy-lint" not in quality_contract.QUALITY_TARGETS


def test_these_contracts_run_on_every_push_to_main() -> None:
    assert "tests_ci/test_copy_lint.py" in CORE_PYTEST_CONTRACT_MODULES


def test_stylint_runs_without_the_hook_repository_git_variables(monkeypatch) -> None:
    from scripts import copy_lint

    monkeypatch.setenv("GIT_DIR", "/repo/.git/worktrees/x")
    monkeypatch.setenv("GIT_INDEX_FILE", "/repo/.git/worktrees/x/index")
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    environment = copy_lint.stylint_environment()
    assert "GIT_DIR" not in environment
    assert "GIT_INDEX_FILE" not in environment
    assert environment["GIT_SSH_COMMAND"] == "ssh -o BatchMode=yes"
