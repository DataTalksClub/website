#!/usr/bin/env python3
"""Read-only readiness plan for already-claimed, mutable CMP learner history.

Compares the previous snapshot (``--old-source``), the final snapshot
(``--new-source``) and the target database's current rows, per claimed source
id, and reports what a guarded update would have to do.  It **writes nothing**:
no apply mode exists.  Output is counts and field names; never a value.

    uv run --frozen python scripts/prod/import_cmp_history_reconciliation_plan.py \\
        --database <restored copy of the target> \\
        --old-source <previous snapshot> --new-source <final snapshot> \\
        [--manifest <new private file>]

Run against a restored COPY of the target; the plan is only as current as that
copy, so re-run on a fresh copy during the freeze.  The optional manifest is
created exclusively, mode 0600, and holds ids, field names and salted digests.
See ``_docs/runbooks/cmp-history-final-reconciliation.md``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.prod.import_cmp_learner_history import (  # noqa: E402
    COHORT_SLUG_OVERRIDES,
    FAMILY_SLUG_OVERRIDES,
)
from scripts.prod.target import add_target_arguments, configure_target  # noqa: E402

SYNC_MODEL = "one-time"
BOOTSTRAPS_EMPTY_DATABASE = False


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    add_target_arguments(parser)
    parser.add_argument("--old-source", type=Path, required=True)
    parser.add_argument("--new-source", type=Path, required=True)
    parser.add_argument("--table", action="append", default=None)
    parser.add_argument("--manifest", type=Path, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    configure_target(parser, args)

    from accounts.models import CmpLearnerClaim
    from courses.services.cmp_history_reconciliation import plan_reconciliation, write_manifest
    from courses.services.cmp_learner_history_import import CmpHistoryImportError

    try:
        user_claims = dict(CmpLearnerClaim.objects.values_list("source_id", "user_id"))
        report, salt = plan_reconciliation(
            args.old_source.resolve(),
            args.new_source.resolve(),
            user_claims=user_claims,
            tables=args.table,
            family_slug_overrides=FAMILY_SLUG_OVERRIDES,
            cohort_slug_overrides=COHORT_SLUG_OVERRIDES,
        )
        if args.manifest is not None:
            write_manifest(report, salt, args.manifest.resolve())
    except (CmpHistoryImportError, FileExistsError) as error:
        print(json.dumps({"error": type(error).__name__ + ":" + str(error)}, indent=2))
        return 1
    print(json.dumps(report.summary(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
