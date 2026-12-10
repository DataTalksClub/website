#!/usr/bin/env python3
"""Record GenMedia decisions CMP already announced on the site's pending rows.

Reads a CMP staff-API export of the GenMedia campaign's registrations (JSON,
kept under ``~/prod``) and, for each site row still pending that is the same
application, records CMP's approve/reject decision without emailing the
applicant again.  See ``courses/services/cmp_genmedia_decision_import.py``.
Run it before the nightly decisions reach the backlog.

Dry-run is the default; ``--apply`` writes.

    uv run --frozen python scripts/prod/import_cmp_genmedia_decisions.py \\
        --database .tmp/local.sqlite3 \\
        --source ~/prod/cmp-genmedia/registrations-20261209.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.prod.target import add_target_arguments, configure_target  # noqa: E402

SYNC_MODEL = "one-time"
BOOTSTRAPS_EMPTY_DATABASE = False


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    add_target_arguments(parser)
    parser.add_argument("--source", required=True, type=Path, help="CMP registrations JSON export")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="record the decisions; without this flag the command is read-only",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    configure_target(parser, args)

    from courses.services.cmp_genmedia_decision_import import (
        CmpGenmediaDecisionImportError,
        import_cmp_genmedia_decisions,
    )

    try:
        result = import_cmp_genmedia_decisions(args.source.expanduser(), apply=args.apply)
    except CmpGenmediaDecisionImportError as error:
        print(json.dumps({"error": str(error)}, sort_keys=True))
        return 1
    print(json.dumps(result.summary(), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
