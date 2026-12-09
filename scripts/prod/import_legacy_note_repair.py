#!/usr/bin/env python3
"""Replace the import note the pre-2024 Zoomcamp import wrote as public copy.

``import_legacy_zoomcamp.py`` used to store "Imported from the archived
DataTalksClub/zoomcamp-scoring history. Learner identity is anonymized; scores
are as graded at the time." as the description of every historical cohort,
homework and project, so it showed up as the homework page lede and meta
description. The importer now writes plain descriptions; this repairs the rows
it already wrote, with the same values:

* a cohort gets the plain schema-2 placeholder ("<course title> <year>
  cohort."), which the course page does not show as a lede;
* a homework gets one factual line ("<cohort title> homework: <title>.") for
  its lede and meta description;
* a project gets an empty description (its page shows none when empty).

Only a description that contains the note is touched; anything an author wrote
since is left alone. Dry run by default; ``--apply`` writes in one
transaction. Replay is safe: a repaired row no longer matches. Output is
aggregate counts only.

    uv run --frozen python scripts/prod/import_legacy_note_repair.py \\
        --database .tmp/copy.sqlite3
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.prod.target import add_target_arguments, configure_target  # noqa: E402

SYNC_MODEL = "one-time"
BOOTSTRAPS_EMPTY_DATABASE = False

#: The text the importer wrote until 2026-12-09, matched as a substring.
LEGACY_NOTE = (
    "Imported from the archived DataTalksClub/zoomcamp-scoring history. "
    "Learner identity is anonymized; scores are as graded at the time."
)
#: The importer's old cohort description: "<course title>, <year> cohort. <note>".
_OLD_COHORT = re.compile(r"(?s)^(?P<course>.+), (?P<year>\d{4}) cohort\.\s*$")


def _cohort_replacement(cohort: Any) -> str:
    from scripts.prod.legacy_zoomcamp.scoring_import import cohort_description

    remainder = cohort.description.replace(LEGACY_NOTE, "").strip()
    match = _OLD_COHORT.match(remainder)
    if match is not None:
        return cohort_description(match["course"], int(match["year"]))
    return remainder


def run(*, apply: bool) -> dict[str, Any]:
    from django.db import transaction

    from courses.models import Cohort, Homework, Project
    from scripts.prod.legacy_zoomcamp.scoring_import import homework_description

    counts: Counter = Counter()
    with transaction.atomic():
        for cohort in Cohort.objects.filter(description__contains=LEGACY_NOTE):
            counts["cohorts"] += 1
            if apply:
                cohort.description = _cohort_replacement(cohort)
                cohort.save(update_fields=["description"])
        for homework in Homework.objects.filter(description__contains=LEGACY_NOTE).select_related(
            "course"
        ):
            counts["homeworks"] += 1
            if apply:
                homework.description = homework_description(homework.course.title, homework.title)
                homework.save(update_fields=["description"])
        for project in Project.objects.filter(description__contains=LEGACY_NOTE):
            counts["projects"] += 1
            if apply:
                project.description = ""
                project.save(update_fields=["description"])
    return {"mode": "apply" if apply else "dry-run", "matched": dict(sorted(counts.items()))}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    add_target_arguments(parser)
    parser.add_argument("--apply", action="store_true", help="write; default is a dry run")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    configure_target(parser, args)
    print(json.dumps(run(apply=args.apply), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
