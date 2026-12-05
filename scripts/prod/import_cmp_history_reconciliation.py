#!/usr/bin/env python3
"""Reconcile already-claimed CMP learner history with the final snapshot.

The history importer skips every source id that already has a claim, so an
answer, submission, peer review or registration edited in CMP after the first
import never reaches the target.  This tool is the guarded repair for those
edits, in two steps over the same two snapshots.  Rows new to the final
snapshot stay with ``import_cmp_learner_history.py --rescan-source``.

Both steps are **dry-run by default**.  Planning writes nothing but an optional
private manifest; ``--apply`` is required to write, and a deployed write still
needs the shared target selector's own production opt-in.

    # 1. Plan: three-way compare per claimed row. Counts and field names only.
    uv run --frozen python scripts/prod/import_cmp_history_reconciliation.py \\
        --database .tmp/production-prep-current.sqlite3 \\
        --old-source <previous snapshot> --new-source <final snapshot> \\
        --manifest <new private file>            # exclusive create, mode 0600

    # 2. Apply: write only the rows the manifest reviewed as safe_update.
    uv run --frozen python scripts/prod/import_cmp_history_reconciliation.py \\
        --deployment-target website-production \\
        --allow-production-write website-production \\
        --old-source <previous snapshot> --new-source <final snapshot> \\
        --manifest <reviewed file> --apply

Plan and apply must run against the same database: the manifest holds that
database's row ids.  The apply re-hashes both snapshots, re-checks the binding
and the claims, and refuses -- with nothing written -- unless everything is
exactly as planned.  See ``_docs/runbooks/cmp-history-final-reconciliation.md``.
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
    parser.add_argument(
        "--old-source", type=Path, required=True, help="previous (already imported) snapshot"
    )
    parser.add_argument("--new-source", type=Path, required=True, help="final snapshot")
    parser.add_argument(
        "--table",
        action="append",
        default=None,
        help="Plan only this source table. Repeatable. Planning only.",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help=(
            "Planning: a new private file to write (exclusive create, mode 0600). "
            "Applying: the reviewed file to apply."
        ),
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help=(
            "write the rows the manifest reviewed as safe_update; without this flag "
            "the command only plans and writes nothing"
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.apply:
        if args.manifest is None:
            parser.error("--apply requires --manifest, the reviewed plan to apply")
        if args.table is not None:
            parser.error("--table plans a subset; an apply takes its tables from the manifest")
    configure_target(parser, args)

    from accounts.models import CmpLearnerClaim
    from courses.services.cmp_history_reconciliation import (
        apply_reconciliation,
        plan_reconciliation,
        write_manifest,
    )
    from courses.services.cmp_learner_history_import import CmpHistoryImportError

    snapshots = {
        "old_source": args.old_source.expanduser(),
        "new_source": args.new_source.expanduser(),
    }
    try:
        # The account claims import_cmp_learners recorded in this same database.
        user_claims = dict(CmpLearnerClaim.objects.values_list("source_id", "user_id"))
        if args.apply:
            report = apply_reconciliation(
                manifest_path=args.manifest,
                user_claims=user_claims,
                family_slug_overrides=FAMILY_SLUG_OVERRIDES,
                cohort_slug_overrides=COHORT_SLUG_OVERRIDES,
                **snapshots,
            ).summary()
        else:
            plan, salt = plan_reconciliation(
                user_claims=user_claims,
                tables=args.table,
                family_slug_overrides=FAMILY_SLUG_OVERRIDES,
                cohort_slug_overrides=COHORT_SLUG_OVERRIDES,
                **snapshots,
            )
            if args.manifest is not None:
                write_manifest(plan, salt, args.manifest)
            report = plan.summary()
    except (CmpHistoryImportError, OSError) as error:
        # A condition code or a file error.  Never a source value.
        print(json.dumps({"error": type(error).__name__ + ":" + str(error)}, indent=2))
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
