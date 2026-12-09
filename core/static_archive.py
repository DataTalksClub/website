"""Carry earlier releases' hashed static files into the next release image.

A page rendered under one release names that release's hashed assets
(``design-system.b0d4b0acb577.css``).  The edge and the page cache keep such a
page for up to a day while about twenty releases ship, and every release image
used to contain only its own hashed files, so the cached page lost its
stylesheet the moment the next deploy went live.

The image build now carries the hashed files of earlier releases forward:

``collect`` (CI, before ``docker build``) reads the ``staticfiles`` trees of
the previous images -- the last main build and the release live in production
-- and copies every hashed file still inside the retention window, with its
``.gz``/``.br`` siblings, into the build context.  Each tree's ledger
(``.release-archive.json``: hashed name -> last time a release referenced it)
travels with the files; the names a previous image still referenced are stamped
"seen now", so a file leaves the archive only once no release has used it for
:data:`RETAIN_SECONDS`.

``merge`` (Dockerfile, after ``collectstatic``) stamps the new release's own
hashed names into the carried ledger and writes it into ``STATIC_ROOT``.  The
carried files were copied there before ``collectstatic``; hashed names are
content addressed, so a file of the same name is the same bytes.

Only hashed names are carried.  An unhashed ``design-system.css`` from an older
image could shadow the current source during ``collectstatic``, and nothing
renders an unhashed URL in production.

Standard library only: ``collect`` runs on the CI host's system Python.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from collections.abc import Iterable, Mapping
from pathlib import Path

LEDGER_NAME = ".release-archive.json"
MANIFEST_NAME = "staticfiles.json"
#: Edge retention is 24 h (7fe46722); twice that covers a page cached just
#: before the last release that still referenced the file.
RETAIN_SECONDS = 48 * 3600
COMPRESSED_SUFFIXES = (".gz", ".br")
_HASHED = re.compile(r"\.[0-9a-f]{12}\.[A-Za-z0-9]+$")


def is_hashed(name: str) -> bool:
    """Return whether ``name`` is a manifest-hashed static file name."""

    return bool(_HASHED.search(name))


def _safe_relative(name: str) -> bool:
    parts = Path(name).parts
    return bool(parts) and not Path(name).is_absolute() and ".." not in parts


def manifest_names(root: Path) -> set[str]:
    """Hashed names the ``staticfiles.json`` manifest in ``root`` references."""

    try:
        payload = json.loads((root / MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    paths = payload.get("paths") if isinstance(payload, dict) else None
    if not isinstance(paths, dict):
        return set()
    return {
        value
        for value in paths.values()
        if isinstance(value, str) and is_hashed(value) and _safe_relative(value)
    }


def read_ledger(root: Path) -> dict[str, float]:
    """The ``name -> last seen`` ledger in ``root``; empty when absent or unreadable."""

    try:
        payload = json.loads((root / LEDGER_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {
        name: float(seen)
        for name, seen in payload.items()
        if isinstance(name, str)
        and isinstance(seen, (int, float))
        and is_hashed(name)
        and _safe_relative(name)
    }


def write_ledger(root: Path, ledger: Mapping[str, float]) -> None:
    (root / LEDGER_NAME).write_text(
        json.dumps(dict(sorted(ledger.items())), indent=0) + "\n", encoding="utf-8"
    )


def _copy_with_variants(source_root: Path, dest_root: Path, name: str) -> int:
    copied = 0
    for suffix in ("", *COMPRESSED_SUFFIXES):
        source = source_root / (name + suffix)
        if not source.is_file():
            continue
        target = dest_root / (name + suffix)
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        copied += 1
    return copied


def collect(sources: Iterable[Path], dest: Path, now: float) -> dict[str, float]:
    """Copy the retained hashed files of every ``sources`` tree into ``dest``.

    Returns the ledger written to ``dest``.  A file is retained when the
    source still references it (its manifest) or its ledger entry is younger
    than :data:`RETAIN_SECONDS`; only files present on disk are carried.
    """

    dest.mkdir(parents=True, exist_ok=True)
    ledger: dict[str, float] = {}
    origin: dict[str, Path] = {}
    for root in sources:
        if not root.is_dir():
            continue
        entries = read_ledger(root)
        for name in manifest_names(root):
            entries[name] = now
        for name, seen in entries.items():
            if now - seen > RETAIN_SECONDS or not (root / name).is_file():
                continue
            if seen >= ledger.get(name, float("-inf")):
                ledger[name] = seen
            origin.setdefault(name, root)
    for name, root in origin.items():
        _copy_with_variants(root, dest, name)
    write_ledger(dest, ledger)
    return ledger


def merge(root: Path, now: float) -> dict[str, float]:
    """Stamp the current manifest into the carried ledger inside ``root``.

    ``root`` is ``STATIC_ROOT`` after ``collectstatic``; the carried files and
    ledger were copied into it before.  Ledger entries whose file is missing
    are dropped so the ledger never promises a file the image lacks.
    """

    ledger = {
        name: seen
        for name, seen in read_ledger(root).items()
        if (root / name).is_file() and now - seen <= RETAIN_SECONDS
    }
    for name in manifest_names(root):
        ledger[name] = now
    write_ledger(root, ledger)
    return ledger


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    collect_parser = commands.add_parser("collect")
    collect_parser.add_argument("--dest", type=Path, required=True)
    collect_parser.add_argument("sources", type=Path, nargs="*")
    merge_parser = commands.add_parser("merge")
    merge_parser.add_argument("--root", type=Path, required=True)
    arguments = parser.parse_args(argv)
    now = time.time()
    if arguments.command == "collect":
        ledger = collect(arguments.sources, arguments.dest, now)
        current = set().union(*(manifest_names(root) for root in arguments.sources))
        print(
            f"static archive: carried {len(ledger)} hashed files "
            f"({len(set(ledger) - current)} from earlier releases) into {arguments.dest}"
        )
    else:
        ledger = merge(arguments.root, now)
        print(f"static archive: {len(ledger)} hashed files in the ledger of {arguments.root}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
