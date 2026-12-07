"""Auto-reseal repository seal & adoption inventory pins in one command (AC9).

Usage:
    uv run python scripts/reseal_contracts.py          # update seals in place
    uv run python scripts/reseal_contracts.py --check  # exit 1 with fix command on drift
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
from collections.abc import Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOYMENT_WORKFLOW_TEST = REPO_ROOT / "core/tests/test_deployment_workflow.py"
ADOPTION_TEST = REPO_ROOT / "core/tests/test_course_platform_adoption.py"

PYPROJECT_SEAL_RE = re.compile(
    r'^(STUDIO_COURSES_PYPROJECT_SHA256\s*=\s*(?:\(\s*)?)"([0-9a-f]{64})"(\s*\)?)$',
    re.MULTILINE,
)
UV_LOCK_SEAL_RE = re.compile(
    r'^(SECURITY_REMEDIATED_UV_LOCK_SHA256\s*=\s*\(\s*\n\s*)"([0-9a-f]{64})"(\s*\n\))$',
    re.MULTILINE,
)
EXPECTED_COMMANDS_RE = re.compile(
    r"^EXPECTED_COMMANDS\s*=\s*\{[^}]*\}",
    re.MULTILINE,
)

ADOPTED_APPS = ("accounts", "api", "studio_courses", "courses")


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def discover_adopted_commands(root: Path = REPO_ROOT) -> dict[str, str]:
    """Discover management commands owned by the adopted platform apps."""

    import sys

    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "website.settings.test")
    os.environ.setdefault("PUBLIC_MEDIA_STORE_BACKEND", "memory")
    import django
    from django.apps import apps as django_apps

    if not django_apps.ready:
        django.setup()
    from scripts.render_course_platform_inventory import command_entries

    return {entry.name: entry.app for entry in command_entries()}


def format_expected_commands(commands: dict[str, str]) -> str:
    lines = ["EXPECTED_COMMANDS = {"]
    for name, app in sorted(commands.items()):
        lines.append(f'    "{name}": "{app}",')
    lines.append("}")
    return "\n".join(lines)


def reseal(
    root: Path = REPO_ROOT,
    *,
    check_only: bool = False,
    include_commands: bool = True,
) -> list[str]:
    """Check or update repository contract seals; return drifted item names."""

    drifted: list[str] = []
    workflow_test_path = root / "core/tests/test_deployment_workflow.py"
    workflow_text = workflow_test_path.read_text(encoding="utf-8")
    updated_workflow = workflow_text

    pyproject_digest = sha256_file(root / "pyproject.toml")
    match_py = PYPROJECT_SEAL_RE.search(updated_workflow)
    if match_py is None:
        raise RuntimeError("Could not locate STUDIO_COURSES_PYPROJECT_SHA256 assignment")
    if match_py.group(2) != pyproject_digest:
        drifted.append("STUDIO_COURSES_PYPROJECT_SHA256")
        updated_workflow = PYPROJECT_SEAL_RE.sub(
            rf'\1"{pyproject_digest}"\3',
            updated_workflow,
            count=1,
        )

    uv_lock_path = root / "uv.lock"
    if uv_lock_path.is_file():
        uv_digest = sha256_file(uv_lock_path)
        match_uv = UV_LOCK_SEAL_RE.search(updated_workflow)
        if match_uv is not None and match_uv.group(2) != uv_digest:
            drifted.append("SECURITY_REMEDIATED_UV_LOCK_SHA256")
            updated_workflow = UV_LOCK_SEAL_RE.sub(
                rf'\1"{uv_digest}"\3',
                updated_workflow,
                count=1,
            )

    if not check_only and updated_workflow != workflow_text:
        workflow_test_path.write_text(updated_workflow, encoding="utf-8")

    if include_commands:
        adoption_path = root / "core/tests/test_course_platform_adoption.py"
        if adoption_path.is_file():
            adoption_text = adoption_path.read_text(encoding="utf-8")
            rendered = format_expected_commands(discover_adopted_commands(root))
            match_cmd = EXPECTED_COMMANDS_RE.search(adoption_text)
            if match_cmd is None:
                raise RuntimeError("Could not locate EXPECTED_COMMANDS in adoption test")
            if match_cmd.group(0) != rendered:
                drifted.append("EXPECTED_COMMANDS")
                if not check_only:
                    updated_adoption = EXPECTED_COMMANDS_RE.sub(
                        rendered,
                        adoption_text,
                        count=1,
                    )
                    adoption_path.write_text(updated_adoption, encoding="utf-8")

    return drifted


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify seals without modifying files; exit 1 with fix command on drift.",
    )
    args = parser.parse_args(argv)
    drifted = reseal(check_only=args.check)
    if args.check:
        if drifted:
            print(
                "Repository contract seals drifted ("
                + ", ".join(drifted)
                + "). Auto-fix in one command:\n"
                "  uv run python scripts/reseal_contracts.py"
            )
            return 1
        print("All repository contract seals are up to date.")
        return 0
    if drifted:
        print("Updated contract seals: " + ", ".join(drifted))
    else:
        print("All repository contract seals already match.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
