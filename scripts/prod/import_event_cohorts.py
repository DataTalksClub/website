#!/usr/bin/env python3
"""Link events to their course cohorts and move event Q&A onto the website.

Dry run by default; ``--apply`` writes.  Three independent steps, each chosen
by its flag (at least one is required):

``--mapping PATH``
    Apply a reviewed event-to-cohort mapping kept outside the repository
    (``~/prod/dtc-data/event-cohort-mapping-<date>/mapping.json``).  The format
    is documented in ``events/cohort_mapping.py``: a list of
    ``{event_public_id | event_id, course_slug, cohort_identifier, confidence,
    evidence[, qna_host]}``.  Only entries at or above ``--min-confidence``
    (default ``high``) are applied; an event already linked to another cohort
    is refused unless ``--replace``.  Nothing outside the mapping is unlinked.
    ``--assign-qna-hosts`` additionally gives every mapped cohort that has no
    shared Q&A room yet one: its earliest linked event still ahead.

``--clean-qna-links``
    Remove the lines/paragraphs that point at the retired external Q&A host
    (``qna.dtcdev.click``) from stored event descriptions.  A link inside a
    longer paragraph is reported for a manual edit and that event is left
    alone.  Each cleaned event gets one redacted ``core.AuditEvent``.

``--open-upcoming-qna``
    Open the website Q&A rooms of published events that have not ended and
    whose room is still ``draft`` (rooms created before rooms opened with
    their event).

The report (JSON on stdout, and ``--output PATH``) carries counts, event ids,
cohort refs and external room slugs -- never description text or personal data.
Every step is idempotent: a replay reports ``unchanged`` and writes nothing.

Rehearse against a copy of the preview dataset:

    PUBLIC_MEDIA_STORE_BACKEND=local PUBLIC_MEDIA_LOCAL_ROOT=<media-store> \\
    uv run --frozen python scripts/prod/import_event_cohorts.py \\
        --database .tmp/<copy>.sqlite3 \\
        --mapping ~/prod/dtc-data/event-cohort-mapping-2026-12-05/mapping.json \\
        --assign-qna-hosts --clean-qna-links --open-upcoming-qna

Production, after the mapping is reviewed (the same flags plus ``--apply``):

    uv run --frozen python scripts/prod/import_event_cohorts.py \\
        --deployment-target website-production \\
        --allow-production-write website-production \\
        --mapping ~/prod/dtc-data/event-cohort-mapping-2026-12-05/mapping.json \\
        --assign-qna-hosts --clean-qna-links --open-upcoming-qna --apply
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.prod.target import add_target_arguments, configure_target  # noqa: E402

SYNC_MODEL = "one-time"
BOOTSTRAPS_EMPTY_DATABASE = False
ACTOR_REF = "system:import-event-cohorts"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    add_target_arguments(parser)
    parser.add_argument(
        "--mapping",
        type=Path,
        default=None,
        help="reviewed event-to-cohort mapping JSON (outside the repository)",
    )
    parser.add_argument(
        "--min-confidence",
        choices=("high", "medium", "low"),
        default="high",
        help="apply only mapping entries at or above this confidence (default high)",
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="move an event already linked to a different cohort to the mapped one",
    )
    parser.add_argument(
        "--assign-qna-hosts",
        action="store_true",
        help="give each mapped cohort without a shared Q&A room its earliest upcoming event's",
    )
    parser.add_argument(
        "--clean-qna-links",
        action="store_true",
        help="remove retired external Q&A links (qna.dtcdev.click) from event descriptions",
    )
    parser.add_argument(
        "--open-upcoming-qna",
        action="store_true",
        help="open the still-draft website Q&A rooms of published events not yet ended",
    )
    parser.add_argument("--apply", action="store_true", help="write; without it only report")
    parser.add_argument("--output", type=Path, default=None, help="also write the report here")
    return parser


def run(
    *,
    mapping: Path | None,
    min_confidence: str,
    replace: bool,
    assign_qna_hosts: bool,
    clean_qna_links: bool,
    open_upcoming_qna: bool,
    apply: bool,
) -> dict[str, Any]:
    """Run the selected steps against the configured database; return the report."""

    from core.audit import AuditWriteContext
    from event_qna.services import open_draft_sessions_of_upcoming_events
    from events.cohort_mapping import apply_cohort_mapping, load_cohort_mapping
    from events.qna_links import clean_event_qna_links, events_with_external_qna_links

    report: dict[str, Any] = {"mode": "apply" if apply else "dry-run"}
    if mapping is not None:
        entries = load_cohort_mapping(mapping.expanduser())
        report["mapping"] = {
            "file": mapping.name,
            **apply_cohort_mapping(
                entries,
                min_confidence=min_confidence,
                apply=apply,
                replace=replace,
                assign_qna_hosts=assign_qna_hosts,
            ),
        }
    if clean_qna_links:
        results = [
            clean_event_qna_links(event, apply=apply, actor_ref=ACTOR_REF).as_dict()
            for event in events_with_external_qna_links()
        ]
        report["qna_links"] = {
            "events_with_links": len(results),
            "cleaned" if apply else "would_clean": sum(1 for item in results if item["changed"]),
            "needs_manual_edit": sum(1 for item in results if item["needs_manual_edit"]),
            "events": results,
        }
    if open_upcoming_qna:
        report["upcoming_qna"] = open_draft_sessions_of_upcoming_events(
            apply=apply, audit_context=AuditWriteContext(actor_ref=ACTOR_REF)
        )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.mapping is None and not args.clean_qna_links and not args.open_upcoming_qna:
        parser.error("choose at least one step: --mapping, --clean-qna-links, --open-upcoming-qna")
    if args.mapping is not None and not args.mapping.expanduser().is_file():
        parser.error(f"--mapping {args.mapping} is not a file")
    configure_target(parser, args)

    from events.cohort_mapping import CohortMappingError

    try:
        report = run(
            mapping=args.mapping,
            min_confidence=args.min_confidence,
            replace=args.replace,
            assign_qna_hosts=args.assign_qna_hosts,
            clean_qna_links=args.clean_qna_links,
            open_upcoming_qna=args.open_upcoming_qna,
            apply=args.apply,
        )
    except CohortMappingError as error:
        print(json.dumps({"error": str(error)}, indent=2))
        return 2
    rendered = json.dumps(report, indent=2, sort_keys=True)
    if args.output is not None:
        args.output.expanduser().write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
