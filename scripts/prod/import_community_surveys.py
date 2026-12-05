#!/usr/bin/env python3
"""Import the historic community-survey exports as closed, aggregate-only editions.

The two Google Forms CSVs live outside the repository in
``~/prod/community-surveys/`` (mode 0600) and are never copied, logged or printed.
Dry-run is the default; ``--apply`` writes. The report is counts only.

* Every non-email column becomes a question of the edition's frozen definition;
  every answer is stored on its own response with the original timestamp.
* Purpose-bound email columns (raffle / results update) are *not* imported: only
  the number of populated cells is reported. No subscription, matching or mail.
* Idempotent: a response's token derives from edition and row position, so a
  re-run adds nothing and a changed export is refused, not merged.
* Editions are closed, ``results_public`` shows aggregate counts only; raw rows
  are never published.

    uv run --frozen python scripts/prod/import_community_surveys.py \\
        --database .tmp/local.sqlite3 --dry-run
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
import uuid
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.prod.community_surveys.schema import EDITIONS, SERIES, Edition  # noqa: E402
from scripts.prod.target import add_target_arguments, configure_target  # noqa: E402

SYNC_MODEL = "one-time"
BOOTSTRAPS_EMPTY_DATABASE = True

SOURCE_DIR = Path.home() / "prod" / "community-surveys"
_NAMESPACE = uuid.UUID("5d3f6c0e-8a52-4d0e-9f7e-6b1c2f0a1d11")
_TIMESTAMP = "%m/%d/%Y %H:%M:%S"


class SurveyImportFailure(RuntimeError):
    """A safe refusal carrying a condition code, never a source value."""


def _kind(edition: Edition, index: int, header: str) -> str:
    if index == 0:
        return "timestamp"
    if index in edition.email_columns:
        return "email"
    if index in edition.text_columns:
        return "text"
    if "(Select all" in header or index in edition.extra_multiple_columns:
        return "multiple"
    return "single"


def _tokens(cell: str) -> list[str]:
    return list(dict.fromkeys(part.strip() for part in cell.split(", ") if part.strip()))


def read_edition(source_dir: Path, edition: Edition) -> tuple[list[str], list[list[str]]]:
    path = source_dir / edition.filename
    try:
        with path.open(newline="", encoding="utf-8") as handle:
            reader = csv.reader(handle)
            header = next(reader)
            rows = list(reader)
    except (OSError, UnicodeDecodeError, StopIteration):
        raise SurveyImportFailure("source_unreadable") from None
    digest = hashlib.sha256(json.dumps(header, ensure_ascii=False).encode()).hexdigest()
    if len(header) != edition.expected_columns or digest != edition.header_sha256:
        raise SurveyImportFailure("source_schema_changed")
    if any(len(row) != len(header) for row in rows):
        raise SurveyImportFailure("ragged_rows")
    if len(rows) != edition.expected_rows:
        raise SurveyImportFailure("row_count_mismatch")
    return header, rows


def build(edition: Edition, header: list[str], rows: list[list[str]]) -> dict[str, Any]:
    """Frozen definition, answers per row and the dry-run report; no values leave here."""
    questions: list[dict[str, Any]] = []
    columns: dict[int, dict[str, Any]] = {}
    omitted = {"empty_columns": 0, "email_cells": 0, "blank_cells": 0}
    kinds: Counter[str] = Counter()
    for index, title in enumerate(header):
        kind = _kind(edition, index, title)
        cells = [row[index].strip() for row in rows]
        populated = [c for c in cells if c]
        if kind == "email":
            omitted["email_cells"] += len(populated)
            continue
        if kind == "timestamp":
            continue
        if not populated:
            omitted["empty_columns"] += 1
            continue
        qid = f"c{index:03d}"
        question: dict[str, Any] = {
            "id": qid,
            "prompt": " ".join(title.split()),
            "required": False,
            "source_column": index,
        }
        if kind == "text":
            question["type"] = "long_text"
        else:
            values = (
                [t for cell in populated for t in _tokens(cell)]
                if kind == "multiple"
                else populated
            )
            options = sorted(dict.fromkeys(values))
            question["type"] = "multiple" if kind == "multiple" else "single"
            question["options"] = [{"value": o, "label": o} for o in options]
        kinds[kind] += 1
        questions.append(question)
        columns[index] = question
        omitted["blank_cells"] += len(cells) - len(populated)
    answers: list[dict[str, Any]] = []
    for row in rows:
        row_answers: dict[str, Any] = {}
        for index, question in columns.items():
            cell = row[index].strip()
            if not cell:
                continue
            row_answers[question["id"]] = _tokens(cell) if question["type"] == "multiple" else cell
        answers.append(row_answers)
    try:
        stamps = [datetime.strptime(row[0].strip(), _TIMESTAMP).replace(tzinfo=UTC) for row in rows]
    except ValueError:
        raise SurveyImportFailure("timestamp_unparseable") from None
    if sum(1 for row in rows for i in edition.email_columns if row[i].strip()) != (
        edition.expected_email_cells
    ):
        raise SurveyImportFailure("email_cell_count_mismatch")
    return {
        "definition": {
            "intro": "",
            "thanks": "",
            "questions": questions,
            "source": {"series": SERIES, "edition": edition.edition, "archived": True},
        },
        "answers": answers,
        "stamps": stamps,
        "report": {
            "edition": edition.edition,
            "source_rows": len(rows),
            "expected_rows": edition.expected_rows,
            "questions_imported": len(questions),
            "questions_by_kind": dict(kinds),
            "omitted": {
                **omitted,
                "email_purpose": edition.email_purpose,
                "email_columns_dropped": len(edition.email_columns),
            },
            "timestamp_assumption": "source zone not exported; stored as UTC",
            "first_response": min(stamps).date().isoformat(),
            "last_response": max(stamps).date().isoformat(),
            "multi_select_split_on": '", " (option labels containing a comma split too)',
        },
    }


def apply_edition(edition: Edition, built: dict[str, Any]) -> dict[str, int]:
    from django.db import transaction

    from surveys.models import Survey, SurveyResponse, SurveyVersion

    with transaction.atomic():
        survey, _ = Survey.objects.get_or_create(
            slug=edition.slug,
            defaults={
                "title": edition.title,
                "series": SERIES,
                "edition": edition.edition,
                "status": Survey.Status.CLOSED,
                "results_public": True,
                "draft_definition": built["definition"],
            },
        )
        version = survey.versions.first()
        if version is None:
            version = SurveyVersion.objects.create(
                survey=survey, number=1, definition=built["definition"]
            )
        elif version.definition != built["definition"]:
            raise SurveyImportFailure("published_definition_differs")
        before = version.responses.count()
        SurveyResponse.objects.bulk_create(
            [
                SurveyResponse(
                    version=version,
                    submission_token=uuid.uuid5(_NAMESPACE, f"{edition.slug}:{position}"),
                    answers=answers,
                    submitted_at=stamp,
                )
                for position, (answers, stamp) in enumerate(
                    zip(built["answers"], built["stamps"], strict=True)
                )
            ],
            ignore_conflicts=True,
        )
        after = version.responses.count()
    if after != edition.expected_rows:
        raise SurveyImportFailure("reconciliation_failed")
    return {"before": before, "created": after - before, "after": after}


def run(*, source_dir: Path | None = None, apply: bool = False) -> dict[str, Any]:
    directory = source_dir or SOURCE_DIR
    editions = []
    for edition in EDITIONS:
        header, rows = read_edition(directory, edition)
        built = build(edition, header, rows)
        report = built["report"]
        report["applied"] = apply
        if apply:
            report["database"] = apply_edition(edition, built)
        editions.append(report)
    return {"editions": editions}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_target_arguments(parser)
    parser.add_argument("--source-dir", type=Path, default=SOURCE_DIR)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Default: write nothing.")
    mode.add_argument("--apply", action="store_true", help="Import the closed editions.")
    args = parser.parse_args(argv)
    configure_target(parser, args)
    try:
        report = run(source_dir=args.source_dir.resolve(), apply=args.apply)
    except SurveyImportFailure as error:
        print(json.dumps({"error": str(error)}, indent=2))
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
