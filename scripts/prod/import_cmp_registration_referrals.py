#!/usr/bin/env python3
"""Carry CMP registration referrals onto ``CourseRegistration.referred_by``.

Reads a CMP SQLite export read-only and links each website registration to the
registration that referred it on CMP: the GenMedia invite-link referrals (same
campaign) and the cross-sell referrals (another campaign).  Both ends match by
campaign slug plus normalized email; a ``referred_by`` already set on the site
is never overwritten.  See ``courses/services/cmp_registration_referral_import.py``.

Dry-run is the default; ``--apply`` writes.  Run after ``import_cmp_learner_history``.

    uv run --frozen python scripts/prod/import_cmp_registration_referrals.py \\
        --database .tmp/local.sqlite3 \\
        --source /data/tmp/rds-export/cmp/rds-prod-20261126-153117.db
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
    parser.add_argument("--source", required=True, type=Path, help="CMP SQLite export")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write the referral links; without this flag the command is read-only",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    configure_target(parser, args)

    from courses.services.cmp_registration_referral_import import (
        CmpRegistrationReferralImportError,
        import_cmp_registration_referrals,
    )

    try:
        result = import_cmp_registration_referrals(args.source.expanduser(), apply=args.apply)
    except CmpRegistrationReferralImportError as error:
        print(json.dumps({"error": str(error)}, sort_keys=True))
        return 1
    print(json.dumps(result.summary(), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
