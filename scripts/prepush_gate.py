"""Pre-push gate: run the fast CI checks before a push to ``main``.

Commits pushed straight to main that fail ruff, mypy, ``makemigrations
--check``, ``manage.py check`` or the quality contract make the CI ``quality``
job cancel the whole run (``ci-gate`` fails) and the deploy workflow's
``Lint and Django checks`` step fail, which blocks the release for that SHA.
This gate runs the same commands locally so such a commit never leaves the
machine.  It is the ``scripts/githooks/pre-push`` hook's only logic.

The checks run against the working tree, so the pushed commit must be ``HEAD``
with no uncommitted tracked changes; anything else would verify code that is not
being pushed.  There is deliberately no skip switch and no retry: a red check is
fixed, not bypassed.  Slow evidence (the full test suites, Playwright, security
scans) stays in CI; run ``uv run python scripts/ci.py test`` / ``test-playwright``
for UI work before pushing.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PROTECTED_REF = "refs/heads/main"
ZERO_SHA = "0" * 40

#: ``scripts/ci.py`` quality tasks that are fast and offline.  A subset of
#: ``scripts.ci.QUALITY_TASKS`` (pinned by a test): lint = ``ruff check``,
#: typecheck = mypy, migrations-check = ``makemigrations --check --dry-run``,
#: django-check = ``manage.py check`` (+ OpenAPI / management-parity checks).
CI_TASKS = (
    "lint",
    "format-check",
    "typecheck",
    "migrations-check",
    "django-check",
    "database-portability-check",
)

#: The deploy-coolify.yml ``Lint and Django checks`` step, verbatim.
DEPLOY_STEP_COMMANDS = (
    ("uv", "run", "ruff", "check", "."),
    ("uv", "run", "python", "manage.py", "makemigrations", "--check", "--dry-run"),
    ("uv", "run", "python", "manage.py", "check"),
)
DEPLOY_STEP_ENVIRONMENT = {
    "DJANGO_SETTINGS_MODULE": "website.settings.test",
    "PUBLIC_MEDIA_STORE_BACKEND": "memory",
}


#: Fast Django contract tests that pin sealed repository bytes (pyproject.toml,
#: workflows).  Editing a sealed file without resealing it fails the CI ``django``
#: job, which the other checks cannot see.
SEAL_TEST_MODULES = ("core.tests.test_deployment_workflow",)


@dataclass(frozen=True)
class Check:
    name: str
    command: tuple[str, ...]
    environment: dict[str, str] | None = None


def checks() -> list[Check]:
    items = [
        Check(f"deploy step: {' '.join(command[2:])}", command, DEPLOY_STEP_ENVIRONMENT)
        for command in DEPLOY_STEP_COMMANDS
    ]
    items.extend(
        Check(
            f"seal contract: {module}",
            ("uv", "run", "python", "manage.py", "test", module),
            DEPLOY_STEP_ENVIRONMENT,
        )
        for module in SEAL_TEST_MODULES
    )
    items.extend(
        Check(f"quality: {task}", ("uv", "run", "python", "scripts/ci.py", task))
        for task in CI_TASKS
    )
    return items


def pushes_to_main(stdin_lines: Iterable[str]) -> list[str]:
    """Local SHAs of every ref update in the hook's stdin that moves ``main``."""

    shas: list[str] = []
    for line in stdin_lines:
        parts = line.split()
        if len(parts) != 4:
            continue
        _local_ref, local_sha, remote_ref, _remote_sha = parts
        if remote_ref == PROTECTED_REF and local_sha != ZERO_SHA:
            shas.append(local_sha)
    return shas


def _git(*arguments: str) -> str:
    return subprocess.run(
        ["git", *arguments], cwd=PROJECT_ROOT, check=True, capture_output=True, text=True
    ).stdout.strip()


def verify_pushed_tree(pushed_shas: Sequence[str], *, git: Callable[..., str] = _git) -> str | None:
    """Why the working tree is not the push, or ``None`` when it is."""

    head = git("rev-parse", "HEAD")
    for sha in pushed_shas:
        if sha != head:
            return (
                f"pushing {sha[:12]} to main but HEAD is {head[:12]}: check out the commit "
                "you push so the gate verifies exactly that code"
            )
    if git("status", "--porcelain", "--untracked-files=no"):
        return "uncommitted tracked changes: commit or revert them so the gate verifies the push"
    return None


def run_checks(
    items: Sequence[Check],
    *,
    runner: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
    environment: dict[str, str] | None = None,
) -> list[str]:
    """Run every check (no early exit) and return the names of the failed ones."""

    import os

    failed: list[str] = []
    for item in items:
        print(f"pre-push gate: {item.name}", file=sys.stderr, flush=True)
        env = {
            **(environment if environment is not None else os.environ),
            **(item.environment or {}),
        }
        result = runner(item.command, cwd=PROJECT_ROOT, env=env, check=False)
        if result.returncode != 0:
            failed.append(item.name)
    return failed


def quality_contract_error() -> str | None:
    from ci.quality_contract import QualityContractError, load_contract

    try:
        load_contract(PROJECT_ROOT)
    except (OSError, QualityContractError) as error:
        return str(error)
    return None


def main(argv: Sequence[str] | None = None, stdin: Iterable[str] | None = None) -> int:
    pushed = pushes_to_main(sys.stdin if stdin is None else stdin)
    if not pushed:
        return 0
    problem = verify_pushed_tree(pushed)
    if problem is not None:
        print(f"pre-push gate BLOCKED the push to main: {problem}", file=sys.stderr)
        return 1
    failed = run_checks(checks())
    contract = quality_contract_error()
    if contract is not None:
        failed.append(f"quality contract: {contract}")
    if failed:
        print(
            "pre-push gate BLOCKED the push to main; CI would fail on: " + "; ".join(failed),
            file=sys.stderr,
        )
        return 1
    print("pre-push gate: all fast CI checks passed", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
