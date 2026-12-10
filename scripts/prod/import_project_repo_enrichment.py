#!/usr/bin/env python3
"""Import the reviewed project-gallery repository enrichment into a database.

One-time import (issue #416).  The reviewed exports live outside this
repository, in ``~/prod/dtc-data/content-staging/``:

* ``project_gallery_repo_enrichment.jsonl`` -- one row per distinct GitHub
  repository submitted to any project: what it does, why it is worth
  reading, observed gaps, topics, availability, and whether it is a
  coursework collection.  Extracted from the repositories themselves
  (README snapshots and live availability probes); nothing upstream is
  going to move, so this is read once at migration.
* ``project_gallery_structured.jsonl`` -- the ``course-structured-v1``
  records extracted from the same README snapshots (technologies, problem
  domain, dataset, metrics, deployment, ...).  Each record is stored whole
  as JSON on the matching enrichment row, keyed on the lowercased
  ``owner/name`` slug the two files share.  The pair is one reviewed
  release: a structured record whose repository has no enrichment row is
  refused rather than silently dropped.

Titles (``--titles-source``, ``--derive-readme-titles``): a separate pass
that writes only ``title``/``title_source``/``card_summary``/``is_coursework``
(and ``confidence`` when given) on rows that already exist, then recomputes
``showcase_ok`` for every row.  A titles file is JSONL, one object per
repository::

    {"repo": "owner/name", "title": "Churn Prediction Service",
     "card_summary": "Predicts telecom churn ...", "is_coursework": false,
     "title_source": "model", "confidence": "high"}

Every value passes ``courses.services.project_titles`` first: a title is
normalised and kept only when it passes the title rules, a summary only when it
passes the summary rules; a record whose title and summary both fail is
rejected and listed (by repository) in the report.  ``--derive-readme-titles``
fills a blank title from the stored README title (``structured.title.value``)
when it passes the same rules.

Rows written through the management API (``source`` ``manual`` or
``agent*``, see ``dtc projects enrichment``) are reviewed by a person or an
agent: neither pass touches them, and the report counts them as
``protected``.

The gallery reads the database only -- public content is database-owned
(``_docs/architecture/database-only-content.md``) -- and a submission whose
repository has no enrichment row renders plainly.  Replay is safe: rows are
keyed on the slug, so a second run reports ``unchanged`` and writes nothing.

    uv run --frozen python scripts/prod/import_project_repo_enrichment.py \\
        --database .tmp/local.sqlite3
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from courses.services.project_titles import (  # noqa: E402
    clean_title,
    summary_problems,
)
from scripts.prod.target import add_target_arguments, configure_target  # noqa: E402

SYNC_MODEL = "one-time"
BOOTSTRAPS_EMPTY_DATABASE = True

CONTENT_STAGING = Path.home() / "prod" / "dtc-data" / "content-staging"
REVIEWED_ENRICHMENT_PATH = CONTENT_STAGING / "project_gallery_repo_enrichment.jsonl"
REVIEWED_STRUCTURED_PATH = CONTENT_STAGING / "project_gallery_structured.jsonl"

STRUCTURED_SCHEMA = "course-structured-v1"

#: The homework/coursework relabel heuristic shared with the enrichment
#: extraction; a repository named or described as a homework dump is labelled
#: coursework rather than capstone.
_HW_NAME = re.compile(r"hw[-_]?(submissions?|dumps?)")
_HW_TEXT_1 = re.compile(r"homework (submissions?|exercises|assignments|solutions|notebooks?)")
_HW_TEXT_2 = re.compile(
    r"(collection|series|repo(sitory)?|folder) of (homework|coursework|exercise)"
)

#: The enrichment fields this import writes, and the JSONL keys they read.
#: Score, cohort, course, and author facts stay upstream -- the model carries
#: only what could not be derived from the submissions alone.
FIELD_MAP = (
    ("effective_url", "effective_url"),
    ("availability", "availability"),
    ("card_summary", "card_summary"),
    ("what_it_is", "what_it_is"),
    ("interesting", "interesting"),
    ("why_check", "why_check"),
    ("improvements", "improvements"),
    ("topics", "topics"),
    ("confidence", "confidence"),
)


class ProjectRepoEnrichmentImportFailure(RuntimeError):
    """A safe refusal that carries a condition code, never a source value."""


def _is_coursework(row: dict[str, Any]) -> bool:
    name = row["repo"].split("/")[-1].lower()
    if "homework" in name or _HW_NAME.search(name):
        return True
    text = " ".join(
        row.get(field) or "" for field in ("card_summary", "what_it_is", "interesting")
    ).lower()
    return bool(_HW_TEXT_1.search(text) or _HW_TEXT_2.search(text))


def _read_jsonl(path: Path, what: str) -> list[dict[str, Any]]:
    if not path.is_file():
        raise ProjectRepoEnrichmentImportFailure(f"{what}_source_not_found")
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict) or not row.get("repo"):
            raise ProjectRepoEnrichmentImportFailure(f"{what}_row_without_repo")
        rows.append(row)
    return rows


def _load_enrichment(path: Path) -> dict[str, dict[str, Any]]:
    rows = _read_jsonl(path, "enrichment")
    keyed: dict[str, dict[str, Any]] = {}
    for row in rows:
        repo_lower = row["repo"].lower()
        if repo_lower in keyed:
            raise ProjectRepoEnrichmentImportFailure("duplicate_enrichment_repo")
        keyed[repo_lower] = row
    return keyed


def _load_structured(path: Path) -> dict[str, dict[str, Any]]:
    rows = _read_jsonl(path, "structured")
    keyed: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.get("schema") != STRUCTURED_SCHEMA:
            raise ProjectRepoEnrichmentImportFailure("unexpected_structured_schema")
        repo_lower = row["repo"].lower()
        if repo_lower in keyed:
            raise ProjectRepoEnrichmentImportFailure("duplicate_structured_repo")
        keyed[repo_lower] = row
    return keyed


#: Owners whose repositories are never a learner's project: the course
#: repositories, the course platform, and private internal repositories such
#: as ``zoomcamp-scoring`` (which a placeholder link once put in front of the
#: enrichment run, and whose private README it then summarised).
INTERNAL_OWNERS = frozenset({"datatalksclub"})


def _is_excluded(row: dict[str, Any]) -> bool:
    """Internal-owner or private repositories are never imported."""

    owner = str(row["repo"]).split("/", 1)[0].strip().lower()
    return owner in INTERNAL_OWNERS or row.get("private") is True


def _owner(repo: str) -> str:
    return str(repo).split("/", 1)[0]


def readme_title(structured: Any, repo: str) -> str:
    """The stored README title of a structured record, when it passes the rules."""

    if not isinstance(structured, dict):
        return ""
    value = (
        (structured.get("title") or {}).get("value")
        if isinstance(structured.get("title"), dict)
        else ""
    )
    return clean_title(str(value or ""), _owner(repo))


def showcase_ok(values: dict[str, Any], repo: str) -> bool:
    """A row the course page showcase may pick: live, high, project, titled, described."""

    return bool(
        not values.get("is_unavailable")
        and values.get("availability", "live") == "live"
        and values.get("confidence") == "high"
        and not values.get("is_coursework")
        and values.get("title")
        and values.get("card_summary")
        and not summary_problems(values["card_summary"], _owner(repo))
    )


def _row_values(row: dict[str, Any], structured: Any = None, current: Any = None) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for field, key in FIELD_MAP:
        values[field] = row.get(key) or ""
    values["availability"] = values["availability"] or "live"
    values["is_unavailable"] = values["availability"] != "live"
    values["is_coursework"] = bool(row.get("is_coursework")) or _is_coursework(row)
    owner = _owner(row["repo"])
    title = clean_title(str(row.get("title") or ""), owner)
    source = str(row.get("title_source") or "model") if title else ""
    if not title:
        title, source = readme_title(structured, row["repo"]), "readme"
        if not title:
            source = ""
    if current is not None and current.title_source == "model" and source != "model":
        # A release without a model title never replaces one a model wrote.
        title, source = current.title, current.title_source
    if not title and current is not None:
        title, source = current.title, current.title_source
    values["title"] = title
    values["title_source"] = source
    values["showcase_ok"] = showcase_ok(values, row["repo"])
    return values


def run(
    *,
    enrichment_source: Path | None = None,
    structured_source: Path | None = None,
    apply: bool = True,
) -> dict[str, Any]:
    """Upsert the reviewed exports, reporting what each pass changed.

    Both files are parsed and cross-checked before anything is written, and
    the writes sit in one transaction, so a refusal or a failure leaves the
    database exactly as it was.
    """
    from django.db import transaction

    from courses.models import ProjectRepoEnrichment

    enrichment_rows = _load_enrichment(enrichment_source or REVIEWED_ENRICHMENT_PATH)
    structured_rows = _load_structured(structured_source or REVIEWED_STRUCTURED_PATH)

    excluded = {
        repo for repo, row in {**structured_rows, **enrichment_rows}.items() if _is_excluded(row)
    }
    enrichment_rows = {repo: row for repo, row in enrichment_rows.items() if repo not in excluded}
    structured_rows = {repo: row for repo, row in structured_rows.items() if repo not in excluded}

    unmatched = sorted(set(structured_rows) - set(enrichment_rows))
    if unmatched:
        raise ProjectRepoEnrichmentImportFailure("structured_without_enrichment_row")

    existing = {row.repo_lower: row for row in ProjectRepoEnrichment.objects.all()}
    # Rows a person or an agent wrote through the management API are never
    # replaced by a generated release.
    protected = {repo_lower for repo_lower, row in existing.items() if row.is_protected}
    enrichment_rows = {repo: row for repo, row in enrichment_rows.items() if repo not in protected}
    structured_rows = {repo: row for repo, row in structured_rows.items() if repo not in protected}
    # A row an earlier import wrote for an excluded repository is removed.
    stale_excluded = [
        row.pk
        for repo_lower, row in existing.items()
        if repo_lower.split("/", 1)[0] in INTERNAL_OWNERS or repo_lower in excluded
    ]
    creates: list[ProjectRepoEnrichment] = []
    updates: list[tuple[ProjectRepoEnrichment, dict[str, Any]]] = []
    unchanged = 0
    for repo, row in enrichment_rows.items():
        repo_lower = repo
        current = existing.get(repo_lower)
        structured_record = structured_rows.get(repo_lower) or (
            current.structured if current is not None else None
        )
        values = _row_values(row, structured_record, current)
        if current is None:
            creates.append(ProjectRepoEnrichment(repo=row["repo"], repo_lower=repo_lower, **values))
            continue
        changed = {
            field: value for field, value in values.items() if getattr(current, field) != value
        }
        if changed:
            updates.append((current, changed))
        else:
            unchanged += 1

    structured_unchanged = 0
    structured_updates: list[tuple[ProjectRepoEnrichment, dict[str, Any]]] = []
    structured_creates = 0
    for repo_lower, record in structured_rows.items():
        target = existing.get(repo_lower)
        if target is not None and target.structured == record:
            structured_unchanged += 1
            continue
        if target is None:
            # A new enrichment row above carries this record at creation.
            record_holder = next((row for row in creates if row.repo_lower == repo_lower), None)
            if record_holder is None:  # pragma: no cover - unmatched refused above
                raise ProjectRepoEnrichmentImportFailure("structured_without_enrichment_row")
            record_holder.structured = record
            structured_creates += 1
            continue
        structured_updates.append((target, record))

    report = {
        "applied": apply,
        "enrichment": {
            "total": len(enrichment_rows),
            "created": len(creates),
            "updated": len(updates),
            "unchanged": unchanged,
        },
        "protected": len(protected),
        "internal_or_private": {
            "skipped": len(excluded),
            "removed": len(stale_excluded),
        },
        "structured": {
            "total": len(structured_rows),
            "created": structured_creates,
            "updated": len(structured_updates),
            "unchanged": structured_unchanged,
        },
    }
    if not apply:
        return report

    with transaction.atomic():
        ProjectRepoEnrichment.objects.filter(pk__in=stale_excluded).delete()
        ProjectRepoEnrichment.objects.bulk_create(creates, batch_size=500)
        for current, changed in updates:
            for field, value in changed.items():
                setattr(current, field, value)
            current.save(update_fields=[*changed, "updated_at"])
        for target, record in structured_updates:
            target.structured = record
            target.save(update_fields=["structured", "updated_at"])
    return report


TITLE_RECORD_KEYS = frozenset(
    {"repo", "title", "card_summary", "is_coursework", "title_source", "confidence"}
)


def validate_title_record(record: Any) -> tuple[dict[str, Any], list[str]]:
    """The writable values of one titles record, and its problems.

    Returns only the fields that passed: a valid title with a failing summary
    still writes the title.  A record with neither is rejected.
    """

    if not isinstance(record, dict) or not isinstance(record.get("repo"), str):
        return {}, ["record_without_repo"]
    problems = [f"unknown_key:{key}" for key in sorted(set(record) - TITLE_RECORD_KEYS)]
    owner = _owner(record["repo"])
    values: dict[str, Any] = {}
    is_coursework = record.get("is_coursework", False)
    if not isinstance(is_coursework, bool):
        problems.append("is_coursework_not_bool")
        is_coursework = False
    values["is_coursework"] = is_coursework
    raw_title = record.get("title") or ""
    title = clean_title(str(raw_title), owner)
    if raw_title and not title:
        problems.append("title_fails_rules")
    if title:
        source = record.get("title_source") or "model"
        if source not in ("model", "readme", "repo"):
            problems.append("bad_title_source")
            source = "model"
        values["title"], values["title_source"] = title, source
    summary = str(record.get("card_summary") or "").strip()
    if is_coursework:
        values["card_summary"] = ""
    elif summary:
        summary_issues = summary_problems(summary, owner)
        if summary_issues:
            problems.append("summary_fails_rules:" + summary_issues[0].split(" (")[0])
        else:
            values["card_summary"] = summary
    confidence = record.get("confidence")
    if confidence is not None:
        if confidence in ("high", "medium", "low"):
            values["confidence"] = confidence
        else:
            problems.append("bad_confidence")
    if "title" not in values and "card_summary" not in values and not is_coursework:
        return {}, problems or ["nothing_to_write"]
    return values, problems


def run_titles(
    *,
    title_sources: list[Path],
    derive_readme_titles: bool = False,
    apply: bool = True,
) -> dict[str, Any]:
    """Write validated titles/summaries onto existing rows; recompute ``showcase_ok``."""

    from django.db import transaction

    from courses.models import ProjectRepoEnrichment

    records: dict[str, dict[str, Any]] = {}
    rejected: dict[str, list[str]] = {}
    partial: dict[str, list[str]] = {}
    for path in title_sources:
        for record in _read_jsonl(path, "titles"):
            repo_lower = str(record["repo"]).lower()
            accepted, problems = validate_title_record(record)
            if not accepted:
                rejected[repo_lower] = problems
                continue
            if problems:
                partial[repo_lower] = problems
            records[repo_lower] = accepted

    existing = {row.repo_lower: row for row in ProjectRepoEnrichment.objects.all()}
    protected = sorted(repo_lower for repo_lower, row in existing.items() if row.is_protected)
    for repo_lower in protected:
        if repo_lower in records:
            rejected[repo_lower] = ["protected_source"]
            del records[repo_lower]
        del existing[repo_lower]
    unknown = sorted(set(records) - set(existing))
    for repo_lower in unknown:
        rejected[repo_lower] = ["no_enrichment_row"]
        del records[repo_lower]

    changes: list[tuple[Any, dict[str, Any]]] = []
    counts = {"from_titles_source": 0, "readme_titles": 0, "showcase_changed": 0}
    after_showcase = 0
    for repo_lower, row in existing.items():
        values = dict(records.get(repo_lower, {}))
        if values:
            counts["from_titles_source"] += 1
        if derive_readme_titles and not row.title and "title" not in values:
            derived = readme_title(row.structured, row.repo)
            if derived:
                values["title"], values["title_source"] = derived, "readme"
                counts["readme_titles"] += 1
        merged = {
            field: values.get(field, getattr(row, field))
            for field in (
                "availability",
                "is_unavailable",
                "is_coursework",
                "confidence",
                "title",
                "card_summary",
            )
        }
        values["showcase_ok"] = showcase_ok(merged, row.repo)
        after_showcase += values["showcase_ok"]
        changed = {field: value for field, value in values.items() if getattr(row, field) != value}
        if "showcase_ok" in changed:
            counts["showcase_changed"] += 1
        if changed:
            changes.append((row, changed))

    report = {
        "applied": apply,
        "titles": {
            "records": len(records) + len(rejected),
            "accepted": len(records),
            "accepted_with_dropped_fields": len(partial),
            "rejected": len(rejected),
            "rows_changed": len(changes),
            **counts,
            "showcase_ok_total": after_showcase,
            "protected": len(protected),
        },
        "rejected": {repo: problems for repo, problems in sorted(rejected.items())},
        "partial": {repo: problems for repo, problems in sorted(partial.items())},
    }
    if not apply:
        return report
    with transaction.atomic():
        for row, changed in changes:
            for field, value in changed.items():
                setattr(row, field, value)
            row.save(update_fields=[*changed, "updated_at"])
    return report


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    add_target_arguments(parser)
    parser.add_argument("--enrichment-source", type=Path, default=REVIEWED_ENRICHMENT_PATH)
    parser.add_argument("--structured-source", type=Path, default=REVIEWED_STRUCTURED_PATH)
    parser.add_argument(
        "--titles-source",
        type=Path,
        action="append",
        default=[],
        help="JSONL of validated title/summary records (repeatable); runs the titles pass only",
    )
    parser.add_argument(
        "--derive-readme-titles",
        action="store_true",
        help="titles pass: fill blank titles from the stored README title when it passes",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate both files against the target database and write nothing.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        configure_target(parser, args)
        if args.titles_source or args.derive_readme_titles:
            report = run_titles(
                title_sources=[path.resolve() for path in args.titles_source],
                derive_readme_titles=args.derive_readme_titles,
                apply=not args.dry_run,
            )
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0
        report = run(
            enrichment_source=args.enrichment_source.resolve(),
            structured_source=args.structured_source.resolve(),
            apply=not args.dry_run,
        )
    except ProjectRepoEnrichmentImportFailure as error:
        print(json.dumps({"error": str(error)}, indent=2))
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
