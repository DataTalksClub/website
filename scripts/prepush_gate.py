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

import re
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

#: Standing owner decisions a direct push to main must never silently roll
#: back (rollback audit, intake d8a1f745 / t4312u).  Every label is
#: ``SimpleTestCase``-only, so the whole list runs with no test-DB setup in
#: well under ten seconds.  ``scripts/ci.py test-owner-behaviour`` runs this
#: exact list, and the ``deploy-coolify.yml`` ``test`` job runs that task on
#: every push, so CI enforces the same list the gate runs locally.
PROTECTED_BEHAVIOUR_TESTS: tuple[str, ...] = (
    # HTML/CSS event-art headline and size rules for the speaker tile.
    "content.tests.test_event_art.ArtHeadlineTests",
    # Lossless WebP illustration masters and their responsive variants.
    "core.tests.test_illustration_assets",
    # No Academy top banner: the shell head plus the inline-note allowlist.
    "core.tests.test_academy_banner.AcademyInlineAllowlistTests",
    # Sitemap index contract (locations, canonical shape, no unsafe XML).
    "content.tests.test_sitemap_contract",
    # Cohort pages stay noindex; family/module/lesson pages stay indexable.
    "core.tests.test_cohort_robots",
    # Registration panel grid items may shrink and wrap (WCAG 1.4.12).
    "courses.tests.test_course_page_partials.CoursePagePartialSourceTests",
    # The cohort page draws Homework first and a second Projects section.
    "courses.tests.test_course_page_design.CoursePageSectionSourceTests",
)

#: A push to main that deletes or re-adds a line another commit touched in
#: this window must name that commit in a ``Supersedes: <sha>`` trailer
#: instead of silently rolling it back.
ROLLBACK_WINDOW = "48.hours.ago"

#: Upper bound on ``git log -S`` probes per push, so a huge diff cannot turn
#: the rollback check into a slow scan.
MAX_ROLLBACK_PROBES = 60

#: ``Supersedes: <sha>`` trailers, full or abbreviated SHAs, one per line.
SUPERSEDES_TRAILER_RE = re.compile(r"(?im)^Supersedes:\s*([0-9a-f]{7,40})\s*$")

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


def protected_behaviour_check() -> Check:
    """The fast standing-owner-decisions Django suite (``PROTECTED_BEHAVIOUR_TESTS``)."""

    return Check(
        "owner-behaviour: protected standing decisions",
        ("uv", "run", "python", "scripts/ci.py", "test-owner-behaviour"),
        DEPLOY_STEP_ENVIRONMENT,
    )


def checks() -> list[Check]:
    items = [
        Check(f"deploy step: {' '.join(command[2:])}", command, DEPLOY_STEP_ENVIRONMENT)
        for command in DEPLOY_STEP_COMMANDS
    ]
    items.append(protected_behaviour_check())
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


def merge_commit_error(pushed_shas: Sequence[str], *, git: Callable[..., str] = _git) -> str | None:
    """Why a pushed SHA is a merge commit, or ``None`` when the push is linear."""

    merges = [
        sha for sha in pushed_shas if len(git("rev-list", "--parents", "-n", "1", sha).split()) > 2
    ]
    if not merges:
        return None
    shown = ", ".join(sha[:12] for sha in merges)
    return (
        f"push to main contains merge commit(s) {shown}: never merge into main, "
        "rebase onto the latest origin/main and push the linear history instead"
    )


def base_sync_error(pushed_shas: Sequence[str], *, git: Callable[..., str] = _git) -> str | None:
    """Why the push is not rebased on the latest ``origin/main``, or ``None``."""

    try:
        git("fetch", "origin")
    except subprocess.CalledProcessError as error:
        return f"cannot fetch origin to verify the push is rebased: {error}"
    try:
        for sha in pushed_shas:
            git("merge-base", "--is-ancestor", "origin/main", sha)
    except subprocess.CalledProcessError:
        return (
            "push to main is not rebased on the latest origin/main: run "
            "git fetch origin && git rebase origin/main, then push again"
        )
    return None


def _is_nontrivial_removed(line: str) -> bool:
    """Whether a removed line is worth a rollback check.

    Blank lines, lone brackets and other short fragments revert all the time
    during rebases; the audit's clobbers removed real rules and guards.
    """

    stripped = line.strip()
    return len(stripped) >= 8 and any(character.isalnum() for character in stripped)


def _removed_lines(diff: str) -> dict[str, list[str]]:
    """Map each file in a unified diff to its non-trivial removed lines."""

    removed: dict[str, list[str]] = {}
    current: str | None = None
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            b_path = line.split(" ")[-1]
            current = b_path[2:] if b_path.startswith("b/") else b_path
        elif current is not None and line.startswith("-") and not line.startswith("---"):
            content = line[1:]
            if _is_nontrivial_removed(content):
                removed.setdefault(current, []).append(content)
    return {path: lines for path, lines in removed.items() if lines}


def _supersedes_trailers(message: str) -> list[str]:
    return [match.group(1).lower() for match in SUPERSEDES_TRAILER_RE.finditer(message)]


def rollback_conflict_error(
    pushed_shas: Sequence[str], *, git: Callable[..., str] = _git
) -> str | None:
    """Why the push reverses another recent commit, or ``None`` when it does not.

    The pushed range (``origin/main`` to the pushed tip, after the base-sync
    guard fetched) is diffed as a whole, so a reversal in an intermediate
    commit is caught too.  A push that deletes or re-adds a non-trivial line
    another commit touched in the last 48 hours must name that commit in a
    ``Supersedes: <sha>`` trailer; otherwise the push is blocked as a
    suspected accidental rollback.  Commits in the push itself never conflict
    with each other.
    """

    try:
        if git("rev-parse", "--is-shallow-repository").strip() == "true":
            print(
                "pre-push gate: shallow clone cannot see 48h of history: "
                "skipping the rollback check",
                file=sys.stderr,
            )
            return None
    except subprocess.CalledProcessError as error:
        print(
            f"pre-push gate: cannot inspect history ({error}): skipping the rollback check",
            file=sys.stderr,
        )
        return None
    pushed_set = set(pushed_shas)
    try:
        trailers = {
            trailer
            for sha in pushed_shas
            for trailer in _supersedes_trailers(git("log", "--format=%B", "-n", "1", sha))
        }
        # The whole pushed range in one diff: the base-sync guard fetched, so
        # origin/main is the pre-push main and this is exactly the push.
        removed = _removed_lines(git("diff", "--unified=0", "origin/main", pushed_shas[-1]))
    except subprocess.CalledProcessError as error:
        print(
            f"pre-push gate: cannot read the push diff ({error}): skipping the rollback check",
            file=sys.stderr,
        )
        return None
    conflicts: dict[str, list[str]] = {}
    probed = 0
    truncated = False
    for path, lines in removed.items():
        for line in dict.fromkeys(lines):
            if probed >= MAX_ROLLBACK_PROBES:
                truncated = True
                break
            probed += 1
            try:
                recent = git(
                    "log",
                    "--format=%H",
                    f"--since={ROLLBACK_WINDOW}",
                    f"-S{line}",
                    "--",
                    path,
                ).split()
            except subprocess.CalledProcessError as error:
                print(
                    f"pre-push gate: history probe failed ({error}): skipping one line",
                    file=sys.stderr,
                )
                continue
            for other in recent:
                if other in pushed_set:
                    continue
                if any(other.startswith(trailer) for trailer in trailers):
                    continue
                conflicts.setdefault(other, []).append(f"{path}: {line.strip()[:80]}")
        if truncated:
            break
    if not conflicts:
        return None
    details = "; ".join(
        f"{sha[:12]} ({'; '.join(sorted(set(sites))[:2])})"
        for sha, sites in sorted(conflicts.items())[:3]
    )
    if truncated:
        details += f"; probed the first {MAX_ROLLBACK_PROBES} removed lines only"
    return (
        "push to main reverses lines touched in the last 48h by "
        f"{details}: if the reversal is intended, add a 'Supersedes: <sha>' "
        "trailer naming each reversed commit to the push's commit message(s)"
    )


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
    for guard in (merge_commit_error, base_sync_error, rollback_conflict_error):
        problem = guard(pushed)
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
