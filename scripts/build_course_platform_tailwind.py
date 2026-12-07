#!/usr/bin/env python3
"""Build the pre-built course-platform Tailwind stylesheet.

The adopted shell (`course_platform_templates/base.html`) used to compile its
Tailwind utilities in the visitor's browser with the runtime Play CDN compiler
(`tailwindcss-3.4.17.js`), blocking first paint and running the compiler on the
main thread. This script compiles the same utilities ahead of time with the
pinned Tailwind CSS CLI (3.4.x) and the shell's own config
(`assets/tailwind/tailwind.course-platform.config.js`), so the site serves a
content-hashed, immutable CSS file and no page loads the runtime compiler.

Usage:
    make course-platform-css          # rebuild the committed output
    make course-platform-css-check    # fail if the committed output is stale

The output is committed (repo convention: vendored course-platform assets are
committed) and `collectstatic` hashes it for production, so the Dockerfile
needs no Node step: the existing `collectstatic` run produces the hashed
immutable asset it serves. CI runs the `-check` variant to keep the committed
file in sync with its inputs.

Note: the Tailwind content scanner reads the raw template text, so ordinary
prose in `course_platform_templates/base.html` can become a utility candidate
(e.g. the word "inline" would emit `.inline`). Keep utility-like words out of
that template's comments, and always rebuild after touching it.
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TAILWIND_VERSION = "3.4.17"
CONFIG = REPO_ROOT / "assets/tailwind/tailwind.course-platform.config.js"
INPUT = REPO_ROOT / "assets/tailwind/course-platform-tailwind.css"
OUTPUT = (
    REPO_ROOT
    / "core/static/core/vendor/course-platform-tailwind/course-platform-tailwind.css"
)
HEADER = """/* Course-platform utilities, pre-built with Tailwind CSS %s.
 * Inputs: assets/tailwind/course-platform-tailwind.css and
 * assets/tailwind/tailwind.course-platform.config.js (the adopted shell's
 * inline config, compiled ahead of time). Rebuild with
 * `make course-platform-css`; do not edit by hand. */
""" % (
    TAILWIND_VERSION,
)


def _npx() -> str:
    executable = shutil.which("npx")
    if executable is None:
        raise SystemExit("npx is required to run the pinned Tailwind CSS CLI")
    return executable


def build(destination: Path) -> None:
    for path in (CONFIG, INPUT):
        if not path.is_file():
            raise SystemExit(f"missing Tailwind build input: {path}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        suffix=".css", delete=False
    ) as handle:
        tmp_output = Path(handle.name)
    try:
        subprocess.run(
            [
                _npx(),
                "--yes",
                f"tailwindcss@{TAILWIND_VERSION}",
                "-i",
                str(INPUT),
                "-o",
                str(tmp_output),
                "--config",
                str(CONFIG),
                "--minify",
            ],
            cwd=REPO_ROOT,
            check=True,
        )
        compiled = tmp_output.read_text(encoding="utf-8").strip() + "\n"
    finally:
        tmp_output.unlink(missing_ok=True)
    if "tailwindcss-3.4.17.js" in compiled or "cdn.tailwindcss.com" in compiled:
        raise SystemExit("built stylesheet references the runtime compiler")
    destination.write_text(HEADER + compiled, encoding="utf-8")


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="rebuild to a temp file and fail if the committed output differs",
    )
    args = parser.parse_args()
    if args.check:
        if not OUTPUT.is_file():
            raise SystemExit(f"missing built stylesheet: {OUTPUT}")
        with tempfile.TemporaryDirectory() as tmp:
            candidate = Path(tmp) / "course-platform-tailwind.css"
            build(candidate)
            if digest(candidate) != digest(OUTPUT):
                raise SystemExit(
                    "committed Tailwind output is stale: run `make course-platform-css`"
                )
        print(f"course-platform Tailwind output is current ({OUTPUT})")
        return 0
    build(OUTPUT)
    print(f"built {OUTPUT} ({OUTPUT.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
