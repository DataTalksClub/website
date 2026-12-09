#!/usr/bin/env python3
"""Load the reviewed course-family sponsors onto ``courses.CourseSponsor``.

A course family's sponsors are links to the sponsor directory (``core.Sponsor``)
that the family landing page draws with the events' sponsor block.  An editor
curates them in the admin on the course family afterwards; this script is only
how a reviewed set gets there, from
``~/prod/dtc-data/content-staging/course_sponsors.json`` (outside this
repository -- see ``_docs/architecture/database-only-content.md``).

The file is a JSON object keyed by course family slug, each an ordered list of
directory sponsor keys with the one line on what the sponsor provides::

    {"production-ai-agents-generative-media": [
        {"sponsor": "nebius", "note": "GPU credits provided by Nebius."}]}

Each listed family's sponsors become exactly that list, in that order; a family
not in the file is left alone.  It never creates a directory sponsor: an unknown
sponsor key is refused (add it to the directory in Studio first), and an
unknown family slug is reported, never invented.  The whole file applies in one
transaction or not at all.  Replaying is safe: a family whose links already
match is not written.

    uv run --frozen python scripts/prod/import_course_sponsors.py \\
        --database .tmp/local.sqlite3 --reviewed-file <file> --dry-run
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.prod.target import configure_target, reviewed_file_parser  # noqa: E402

SYNC_MODEL = "one-time"
BOOTSTRAPS_EMPTY_DATABASE = False

REVIEWED_PATH = Path.home() / "prod" / "dtc-data" / "content-staging" / "course_sponsors.json"

NOTE_MAX_LENGTH = 200


class CourseSponsorImportFailure(RuntimeError):
    """A safe refusal that names the slug or key, never a whole source row."""


def load_reviewed(path: Path) -> dict[str, list[tuple[str, str]]]:
    """The reviewed file as ``{slug: [(sponsor key, note), ...]}``, validated."""

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise CourseSponsorImportFailure(
            f"cannot read reviewed file: {type(error).__name__}"
        ) from None
    if not isinstance(data, dict):
        raise CourseSponsorImportFailure("reviewed file must map family slugs to lists")
    reviewed: dict[str, list[tuple[str, str]]] = {}
    for slug, entries in data.items():
        if not isinstance(entries, list):
            raise CourseSponsorImportFailure(f"{slug}: sponsors must be a list")
        rows: list[tuple[str, str]] = []
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) - {"sponsor", "note"}:
                raise CourseSponsorImportFailure(f"{slug}: each entry is {{sponsor, note}}")
            key = str(entry.get("sponsor") or "").strip()
            note = str(entry.get("note") or "").strip()
            if not key:
                raise CourseSponsorImportFailure(f"{slug}: an entry has no sponsor key")
            if key in {row[0] for row in rows}:
                raise CourseSponsorImportFailure(f"{slug}: sponsor {key} is listed twice")
            if len(note) > NOTE_MAX_LENGTH:
                raise CourseSponsorImportFailure(f"{slug}: note for {key} is too long")
            rows.append((key, note))
        reviewed[slug] = rows
    return reviewed


def run(*, path: Path | None = None, apply: bool = True) -> dict[str, Any]:
    from django.db import transaction

    from core.models import Sponsor
    from courses.models import Course, CourseSponsor

    data = load_reviewed(path or REVIEWED_PATH)
    families = {course.slug: course for course in Course.objects.filter(slug__in=list(data))}
    missing_slugs = sorted(set(data) - set(families))
    wanted_keys = {key for rows in data.values() for key, _note in rows}
    sponsors = {sponsor.key: sponsor for sponsor in Sponsor.objects.filter(key__in=wanted_keys)}
    unknown = sorted(wanted_keys - set(sponsors))
    if unknown:
        raise CourseSponsorImportFailure(
            f"unknown sponsor key(s): {', '.join(unknown)}; add them to the directory first"
        )

    changed: list[tuple[Any, list[tuple[str, str]]]] = []
    for slug, rows in data.items():
        course = families.get(slug)
        if course is None:
            continue
        current = [
            (link.sponsor.key, link.note)
            for link in CourseSponsor.objects.filter(course=course)
            .select_related("sponsor")
            .order_by("position", "id")
        ]
        if current != rows:
            changed.append((course, rows))

    if apply and changed:
        with transaction.atomic():
            for course, rows in changed:
                CourseSponsor.objects.filter(course=course).delete()
                for position, (key, note) in enumerate(rows):
                    CourseSponsor.objects.create(
                        course=course, sponsor=sponsors[key], position=position, note=note
                    )

    return {
        "total": len(data),
        "updated": len(changed) if apply else 0,
        "would_update": len(changed),
        "would_update_slugs": sorted(course.slug for course, _rows in changed),
        "missing_slugs": missing_slugs,
        "applied": apply,
    }


def main(argv: list[str] | None = None) -> int:
    parser = reviewed_file_parser(__doc__, REVIEWED_PATH)
    args = parser.parse_args(argv)
    try:
        configure_target(parser, args)
        report = run(path=args.reviewed_file.resolve(), apply=not args.dry_run)
    except CourseSponsorImportFailure as error:
        print(json.dumps({"error": str(error)}, indent=2))
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
