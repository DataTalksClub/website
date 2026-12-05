# CMP history: final-snapshot reconciliation of already-claimed rows

## Problem

`import_cmp_learner_history.py --rescan-source` resets watermarks but skips every source id that
already has a `CmpHistoryClaim`. Evidence from the 2026-12-05 morning vs 18:00 CET snapshots:
5 answers changed `answer_text`, 2 submissions changed timestamps / learning-in-public / time,
1 peer review was edited, 34 registration state rows changed. None of these reach the target.

## Tool (read-only, no apply mode)

`scripts/prod/import_cmp_history_reconciliation_plan.py --database <restored COPY of target>
--old-source <previous snapshot> --new-source <final snapshot> [--manifest <new file>]`

Service: `courses/services/cmp_history_reconciliation.py`. Three-way compare per claimed source id
through the importer's own `TablePlan.build` (so only columns the importer writes are compared):
**old** snapshot row, **new** snapshot row, **target** row now. Default scope: registrations,
submissions, answers, project submissions, peer reviews (`--table` narrows).

Per changed field: `safe_update` (target == old), `already_applied` (target == new),
`conflict` (target == neither: native edit newer than the old snapshot; never overwritten).
Per row: `source_deleted`, `target_missing`, `no_baseline`, unresolved buckets (this is where
excluded legacy AISL cohorts land), `unclaimed_in_new` (left to the normal importer).
`ready` is true only with zero conflicts/mixed rows and zero missing targets.

Privacy: stdout has counts and field names only. The manifest (exclusive create, 0600) has source
and target ids, field names, outcomes and salted HMAC digests, never values; keep it on the host
with the snapshots. Provider tokens, `email_confirmation_*`, sessions and OAuth tables are never
mapped by the importer, so are never read into a comparison. Run against a restored copy of the
target, and again on a fresh copy during the freeze; the plan is only as current as that copy.

## Deletes

A claimed id absent from the final snapshot is reported as `source_deleted`. The tool has no delete
path; the claim, progress row and target row stay (lossless). Default decision: keep as historical
record. Any removal is a separate, per-id reviewed action, out of scope here.

## Proposed guarded apply (NOT implemented; needs operator sign-off)

1. Freeze; take the final snapshot; record its SHA-256; restore a target copy; run the plan.
2. Review the aggregate report and manifest: resolve every `conflict`/`target_missing` first.
3. A later apply command would consume the reviewed manifest, and per row inside one transaction
   re-read the target and write only the `safe_update` fields whose target digest still equals the
   reviewed one (compare-and-set), via `QuerySet.filter(pk=..., <field>=<old>).update(...)` so no
   `save()` side effects run. Anything that drifted is skipped and reported. No schema change, no
   permission change, no claim edits.
4. Re-run the plan: every reviewed row must read `already_applied`, zero `safe_update`.
5. Then run the normal `--rescan-source` importer for rows new to the final snapshot.

## Verification

`courses/tests/test_cmp_history_reconciliation.py` (synthetic SQLite only; real snapshots are on
Hetzner and were not read).
