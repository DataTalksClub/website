#!/usr/bin/env python3
"""Restore missing cohort certificate URLs from zoomcamp-scoring graduate CSVs.

One-time import (safe to replay -- never overwrites existing certificate URLs).

    deploy/oneoff.sh run --name historical-certs-de2024 \\
        --input ~/git/zoomcamp-scoring/courses/dezoomcamp-2024/graduates-01.csv \\
        -- python scripts/prod/import_historical_certificates.py \\
           --deployment-target website-production \\
           --allow-production-write website-production \\
           --cohort de-zoomcamp-2024 \\
           --csv /oneoff/input/graduates-01.csv \\
           --url-prefix dezoomcamp/2024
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
    parser.add_argument("--cohort", required=True, help="Existing cohort slug.")
    parser.add_argument(
        "--csv",
        required=True,
        type=Path,
        help="Path to zoomcamp-scoring graduates CSV (columns: email, name, hash).",
    )
    parser.add_argument(
        "--url-prefix",
        required=True,
        help="Certificate S3 path prefix (e.g. dezoomcamp/2024 or smazoomcamp/2024).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute counts against the target database without writing.",
    )
    args = parser.parse_args(argv)

    configure_target(parser, args)

    from courses.services.historical_certificate_import import (
        HistoricalCertificateImportError,
        import_historical_certificates,
    )

    try:
        report = import_historical_certificates(
            cohort_slug=args.cohort,
            csv_path=args.csv.resolve(),
            url_prefix=args.url_prefix,
            apply=not args.dry_run,
        )
    except HistoricalCertificateImportError as error:
        print(json.dumps({"error": str(error)}, indent=2))
        return 1

    print(json.dumps(report.as_dict(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
