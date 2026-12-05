"""Point this repository's Git at the versioned ``scripts/githooks`` directory.

``core.hooksPath`` lives in the repository's shared config, so one install
covers the main checkout and every linked worktree.  Run through ``scripts/ci.py install-git-hooks``
and ``scripts/ci.py setup``.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

HOOKS_DIRECTORY = "scripts/githooks"
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def install(root: Path = PROJECT_ROOT) -> None:
    hook = root / HOOKS_DIRECTORY / "pre-push"
    if not hook.is_file():
        raise SystemExit(f"missing versioned hook: {hook}")
    hook.chmod(hook.stat().st_mode | 0o111)
    subprocess.run(
        ["git", "config", "core.hooksPath", HOOKS_DIRECTORY],
        cwd=root,
        check=True,
    )


def main() -> int:
    install()
    print(f"core.hooksPath={HOOKS_DIRECTORY} (pre-push gate active)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
