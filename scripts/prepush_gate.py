"""Pre-push gate: run the fast CI checks before a push to ``main``.

Commits pushed straight to main that fail ruff, mypy, ``makemigrations
--check``, ``manage.py check`` or the quality contract make the CI ``quality``
job cancel the whole run (``ci-gate`` fails) and the deploy workflow's
``Lint and Django checks`` step fail, which blocks the release for that SHA.
This gate runs the same commands locally so such a commit never leaves the
machine.  It is the ``scripts/githooks/pre-push`` hook's only logic.

The copy lint (``scripts/ci.py copy-lint``) is in the gate as well, since
``deploy-coolify.yml`` runs it on every push: a template whose copy fails it
cannot leave the machine either.  It needs the network only for its first run
on a machine, which caches stylint.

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
if str(PROJECT_ROOT) not in sys.path:
    # `python scripts/prepush_gate.py` puts scripts/ first on sys.path, where
    # scripts/ci.py would shadow the ci/ package for `import ci...` below.
    # The hook runs `python -m scripts.prepush_gate` from the root; putting
    # the root first makes both invocations resolve the same ci package.
    sys.path.insert(0, str(PROJECT_ROOT))
PROTECTED_REF = "refs/heads/main"
ZERO_SHA = "0" * 40

#: ``scripts/ci.py`` quality tasks that are fast and offline (copy-lint once
#: stylint is cached).  A subset of ``scripts.ci.QUALITY_TASKS`` (pinned by a
#: test): lint = ``ruff check``, typecheck = mypy, migrations-check =
#: ``makemigrations --check --dry-run``, django-check = ``manage.py check``
#: (+ OpenAPI / management-parity checks), copy-lint = stylint over public
#: template body copy.
CI_TASKS = (
    "copy-lint",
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


#: Advisory repository seal checks: warn with the one-command auto-fix rather
#: than blocking urgent hotfix pushes (full seal suite runs in scheduled-heavy.yml, AC9).
ADVISORY_SEAL_COMMAND: tuple[str, ...] = (
    "uv",
    "run",
    "python",
    "scripts/reseal_contracts.py",
    "--check",
)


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


USAGE = """usage: prepush_gate.py [--help]

Git pre-push hook logic (invoked by scripts/githooks/pre-push with the hook's
remote args and the ref-update lines on stdin), and a manual mode for agents.

  uv run python scripts/prepush_gate.py          gate HEAD as a push to main
  uv run python scripts/prepush_gate.py --help   print this usage and exit 0

Manual mode (no hook args) never reads stdin, so it never blocks on a tty and
an empty or unparseable hook stdin can never count as a silent pass: it gates
the current HEAD with the same HEAD/clean-tree check and the same fast CI
checks, and prints what it checked. Hook mode (any hook arg, as passed by git)
reads the ref lines from stdin and behaves exactly as before.
"""


def _gate(pushed: Sequence[str], *, manual: bool) -> int:
    if manual:
        print(
            "pre-push gate: manual run (no hook args): gating HEAD "
            f"{pushed[0][:12] if pushed else '?'} as a push to main",
            file=sys.stderr,
        )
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


def main(argv: Sequence[str] | None = None, stdin: Iterable[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "-h" in args or "--help" in args:
        print(USAGE, end="")
        return 0
    if stdin is not None:
        # Explicit stdin (unit tests / programmatic hook simulation):
        # behave exactly as the historic hook.
        pushed = pushes_to_main(stdin)
        if not pushed:
            return 0
        return _gate(pushed, manual=False)
    if args:
        # Real git pre-push hook: git feeds the ref-update lines on stdin
        # (a pipe with EOF, so this read does not block on a tty).
        pushed = pushes_to_main(sys.stdin)
        if not pushed:
            return 0
        return _gate(pushed, manual=False)
    # Manual run by hand (no hook args): never touch sys.stdin, so a tty can
    # never block and an empty/unparseable hook stdin can never silently pass.
    # Gate the current HEAD as a push to main instead.
    head = _git("rev-parse", "HEAD")
    return _gate([head], manual=True)


if __name__ == "__main__":
    raise SystemExit(main())
