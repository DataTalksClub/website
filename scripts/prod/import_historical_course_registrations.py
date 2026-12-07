#!/usr/bin/env python3
"""Restore historical course registrations from Mailchimp exports into CourseRegistration.

One-time import (safe to replay -- deduplicated by normalized email per cohort).
Reads all status CSVs in the Mailchimp export directory (subscribed,
unsubscribed, cleaned), maps reviewed cohort tags to existing ``Cohort`` rows,
creates an inactive historical ``RegistrationCampaign`` per cohort, preserves
original timestamps, and tags every created ``CourseRegistration`` row in
``source`` with ``--batch-tag`` for clean rollback.

    uv run --frozen python scripts/prod/import_historical_course_registrations.py \\
        --database .tmp/local.sqlite3 \\
        --export-dir ~/prod/dtc-data/mailchimp-export-2026-11-26 \\
        --dry-run

    deploy/oneoff.sh run --name historical-course-registrations \\
        --input ~/prod/dtc-data/mailchimp-export-2026-11-26 \\
        -- python scripts/prod/import_historical_course_registrations.py \\
           --deployment-target website-production \\
           --allow-production-write website-production \\
           --export-dir /oneoff/input/mailchimp-export-2026-11-26 \\
           --batch-tag mc-20261126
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    add_target_arguments(parser)
    parser.add_argument(
        "--export-dir",
        required=True,
        type=Path,
        help="Directory holding the Mailchimp export CSVs, read in place.",
    )
    parser.add_argument(
        "--batch-tag",
        default="mc-20261126",
        help="Tag stored in CourseRegistration.source (<= 32 chars) for rollback.",
    )
    parser.add_argument(
        "--cohort",
        action="append",
        dest="cohorts",
        help="Optional cohort slug filter (repeatable).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute counts against the target database without writing.",
    )
    args = parser.parse_args(argv)

    configure_target(parser, args)

    from courses.services.historical_registration_import import (
        HistoricalRegistrationImportError,
        import_historical_course_registrations,
    )

    try:
        result = import_historical_course_registrations(
            export_dir=args.export_dir.resolve(),
            batch_tag=args.batch_tag,
            apply=not args.dry_run,
            cohort_slugs=args.cohorts,
        )
    except HistoricalRegistrationImportError as error:
        print(json.dumps({"error": str(error)}, indent=2))
        return 1

    print(json.dumps(result.as_dict(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
