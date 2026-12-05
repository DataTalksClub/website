# CMP history: final-snapshot reconciliation of already-claimed rows

## Problem

`import_cmp_learner_history.py --rescan-source` resets watermarks but skips every source id that
already has a `CmpHistoryClaim`. That is right for the first load and wrong for a final snapshot:
answers, submissions, peer reviews and registration state keep changing in CMP until the freeze,
and a claimed row never sees the change. The readiness plan measured it on the 2026-12-05 morning
vs 18:00 CET snapshots: 5 answers changed `answer_text`, 2 submissions changed timestamps /
learning-in-public / time, 1 peer review was edited, 34 registration state rows changed.

This tool is the guarded repair for those **edits**. Rows new to the final snapshot stay with the
normal importer (`--rescan-source`).

## Tool

`scripts/prod/import_cmp_history_reconciliation.py` over
`courses/services/cmp_history_reconciliation.py`. Two steps over the same two snapshots, both
dry-run by default:

```
# 1. Plan: writes nothing but an optional private manifest.
uv run --frozen python scripts/prod/import_cmp_history_reconciliation.py \
    <target> --old-source <previous snapshot> --new-source <final snapshot> \
    [--manifest <new file outside the repository>] [--table <source table>]

# 2. Apply: writes only what the reviewed manifest calls safe_update.
uv run --frozen python scripts/prod/import_cmp_history_reconciliation.py \
    <target> --old-source <previous snapshot> --new-source <final snapshot> \
    --manifest <reviewed file> --apply
```

`<target>` is the shared selector every `scripts/prod` entry point takes: `--database PATH` for a
local SQLite file, or `--deployment-target website-production
--allow-production-write website-production` for production. The selector has no read-only
deployed mode, so **the plan needs both production flags too**, although it writes nothing.

Plan and apply must run against the **same database**: the manifest holds that database's row ids
and the database UUID recorded in the history importer's binding.

### Plan

Per claimed source id it is a three-way compare, computed live:

* **old** -- the row as the *previous* (already imported) snapshot holds it;
* **new** -- the row as the *final* snapshot holds it;
* **target** -- the row the claim points at, as it is right now.

Both snapshot rows go through the importer's own `TablePlan.build` with the same alias overrides
the importer runs with, so the compared values are exactly the columns the importer would write.
Every table the history importer owns is compared (all nine); `--table` narrows.

Only **trusted** columns are ever compared, hashed or written: `TRUSTED_FIELDS` in the service,
pinned in both directions against the importer's builders by a test. Never a primary key, a
parent or a natural key (`IDENTITY_FIELDS`), never `email_confirmation_token` and its send
bookkeeping, `referred_by`, a project `description` or a review's `criteria_scores` -- those belong
to the running application.

Per changed field (`old != new`):

| Outcome | Means | Apply writes it? |
| --- | --- | --- |
| `safe_update` | target still equals `old`: nobody touched it natively | yes |
| `already_applied` | target already equals `new` | nothing to do |
| `conflict` | target equals neither: a native edit newer than the old snapshot | never |
| `alias_conflict` | two CMP rows collapsed onto one target row disagree about the field | never |

Per claimed row:

| Outcome | Means |
| --- | --- |
| `mixed` | some changed fields safe, others in conflict; left whole |
| `identity_changed` | a parent or natural-key column moved between the snapshots; a re-pointing, not an edit |
| `source_deleted` | claimed id absent from the final snapshot -- see [Deletes](#deletes) |
| `target_missing` | the claim points at a pk that no longer exists |
| `no_baseline` | claimed id absent from the old snapshot; compared against `new` only, so never `safe_update` |
| unresolved bucket | a parent does not resolve; the row is never examined |
| `unclaimed_in_new` | new to the final snapshot; left to the normal importer |

The excluded legacy cohorts (`ai-bootcamp-2025`, `ai-buildcamp-2`, `ai-buildcamp-3`, `ai-hero-2025`,
`ai-hero-2026`) and the test campaign were never imported, so nothing of theirs is claimed and
nothing of theirs is reconciled. Their exclusion is unchanged.

The summary carries `source_sha256`, `baseline_sha256` (the two snapshot files), and
`baseline_matches_binding`: true when the previous snapshot is the one the history importer is
currently bound to. When it is false, rows the importer claimed from another snapshot read as
`no_baseline` or `conflict` here -- see [More than two snapshots](#run-order-at-the-freeze).
`ready` is true only with zero `conflict`, `mixed`, `identity_changed` and missing targets. It is
advisory: an apply never needs it.

### Apply

The apply takes the rows the manifest reviewed as `safe_update` and nothing else. Rows reviewed
as anything else are counted under `skipped_reviewed` and never written.

Refused, with nothing written, when anything the plan relied on has moved:

| Code | What moved |
| --- | --- |
| `manifest-unreadable`, `manifest-version-unsupported`, `manifest-invalid` | the manifest is missing, not version 2, names an untrusted column, a forbidden table or a malformed entry -- including a row called `safe_update` whose fields are not all `safe_update`, or whose reviewed target value is not the baseline value |
| `source-not-standalone` | a `-wal`, `-shm` or `-journal` file sits beside a snapshot, so its bytes are not what the SHA covers |
| `baseline-changed-since-plan`, `source-changed-since-plan` | either snapshot file no longer hashes to the recorded SHA-256 |
| `binding-changed-since-plan` | the history importer's binding moved: an import or rescan ran in between |
| `target-database-differs` | this is not the database that was planned against |
| `claims-changed-since-plan` | a claim the manifest relies on no longer maps to the same row |
| `plan-stale` | a rebuilt `old` or `new` row -- as a whole and field by field -- no longer digests to what was reviewed (a claim, an alias or the code changed how it is built, or the manifest was edited) |

What a write requires, then, is proved rather than trusted from the manifest: the live target value
equals the reviewed one, the reviewed one is the baseline value, and the baseline value is rebuilt
from the snapshot file the SHA covers. A hand-edited manifest cannot aim a write at a row that was
edited natively.

Then, inside **one transaction**, per row: lock the target (`select_for_update`), prove every
changed field still digests to the reviewed target value, and write the final snapshot's values
with `QuerySet.update`. No `save()` runs -- so neither `CourseRegistration.save()` nor
`Enrollment.save()` can refill a blank course or invent a leaderboard name -- no signal fires and
no email leaves the process. A row that moved after planning is left whole and counted:

* `applied_rows`, `applied_fields` -- written;
* `already_applied` -- the target already equals `new` by the time we get there (a replay, or the
  second of two CMP rows collapsed onto one target);
* `drifted` -- the target is neither the reviewed `old` nor `new`: a native change made after
  planning. Nothing was written for it; re-plan to see it as the `conflict` it now is.

The apply never creates, edits or removes a claim, a progress row or the binding, and never
deletes anything. A failure mid-apply rolls the whole transaction back.

## Privacy

stdout and exit codes carry counts, field names, outcome codes and file digests -- never a value.
Errors are condition codes. The manifest is created exclusively, mode 0600, and holds source and
target ids, field names, outcomes and per-field HMAC-SHA256 digests keyed by a per-run random salt
stored beside them. It is still learner-adjacent: a low-entropy value (a boolean, a small integer,
a `status`) can be brute-forced from digest plus salt. Keep it outside the repository or in the
gitignored `.tmp/`, on the host that holds the snapshots, and delete it once the apply is verified.

## Deletes

A claimed id absent from the final snapshot is reported as `source_deleted` and left exactly as it
is: no row, claim or progress entry is removed or edited. The operator decides per table between
"keep as historical record" (the default, lossless) and a separately reviewed, per-id action. This
tool has no delete code path.

## Run order at the freeze

Nothing here has been run against production. The order the tool is built for:

1. Freeze CMP. Take the final snapshot and record its SHA-256. Keep the previous snapshot -- the
   one the history importer's binding names (`CmpHistoryImportBinding.source_sha256`).
2. Run `import_cmp_content.py` against the final snapshot first, so rows that resolve only through
   a homework, question, project or criterion new in that snapshot can be built at all.
3. Take a database backup, as before any production write.
4. **Plan** against the database you will apply to, with `--manifest <new private file>`. On
   production that is the live target under both flags.
5. Read the summary, then the manifest for anything under `conflict`, `mixed`, `identity_changed`,
   `alias_conflict` or `target_missing`. A native edit newer than the previous snapshot wins by
   design; decide each such row by hand. Resolve `target_missing` before applying.
6. **Apply** with the same two snapshot paths and the reviewed manifest.
7. **Plan again** with the same pair: every applied row must read `already_applied` and
   `safe_update_rows_total` must be 0. Delete both manifests.
8. Run `import_cmp_learner_history.py --rescan-source --source <final snapshot>` for rows new to
   the final snapshot. The rebinding to the final snapshot happens there; this tool never rebinds.
   A plan made after step 8 still works: the apply only requires the binding to be unchanged
   *since that plan*.

**More than two snapshots.** Claims do not record which snapshot they came from. If the importer
ran on more than two (a first import from A, then a rescan from C, now the final F), run one
plan/apply pair per adjacent pair in order -- A to C, then C to F -- using each pair's own
`--old-source`. With a skipped hop, rows claimed from the skipped snapshot read as `no_baseline`
and rows edited before it read as `conflict`; both are safe and both are left alone.

## What changed since the readiness plan (39db927b)

That commit shipped the three-way compare as a read-only plan over five tables and proposed an
apply. Review of it, and of the full importer, changed four things:

* **Scope is every table the importer owns.** A peer-review edit is also an edit to its criteria
  responses and evaluation scores, and a certificate issued after the first import exists only as
  `courses_enrollment.certificate_url`. The same guards apply to every table, so a wider scope
  adds no new kind of write.
* **Only trusted columns are compared.** The plan compared every concrete column, so on a row with
  no baseline a native `email_confirmation_token` or `referred_by` would have been reported as a
  conflict.
* **Parents and natural keys are identity, not fields.** The plan would have written a moved
  `question_id` or `course_id` as an ordinary update.
* **Two CMP rows on one target are handled.** The importer collapses them by natural key; where
  they now disagree, neither is applied.

Also: whole-row digests in the manifest (`plan-stale`), the database UUID (`target-database-differs`),
the WAL sidecar guard, and the script lost its `_plan` suffix because it now applies. The readiness
commit had not opted its new files into `scripts/ci.py`, so it failed
`ci/tests/test_adoption_gate_coverage.py`; they are opted in now and pass strict mypy.

## Verification

Synthetic sources only; no real export is read and no personal data reaches the suite.

```
uv run --frozen python -m pytest courses/tests/test_cmp_history_reconciliation.py -q
uv run --frozen python -m pytest scripts/tests/test_cmp_history_reconciliation_cli.py \
    scripts/tests/test_prod_conventions.py ci/tests/test_adoption_gate_coverage.py -q
uv run --frozen python scripts/ci.py lint && uv run --frozen python scripts/ci.py typecheck
```

The service suite covers: post-plan native drift, a replay, a native conflict, a source delete,
both alias kinds (a slug override and two CMP rows on one target), confirmation secrets, an
identity change, no-baseline rows, excluded cohorts and the test campaign, every refusal code, a
mid-apply rollback, all nine tables, and that no signal or email fires and no claim, progress row
or binding entry moves.

The row lock is PostgreSQL behaviour that SQLite cannot show, so the service suite also has a
PostgreSQL half. It takes the `postgres-confirm-regression` CI job's path: a throwaway
PostgreSQL, `website.settings.test_postgres` and Django's runner. pytest cannot run it: its
`conftest.py` seeds every test database with the reviewed reference data, which that engine's
event-completeness trigger refuses.

```
docker run -d --rm --name dtc-cmp-recon-pg \
  -e POSTGRES_USER=dtc -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_DB=dtc_test \
  -p 127.0.0.1:5432:5432 postgres:16-alpine
until docker exec dtc-cmp-recon-pg pg_isready -h 127.0.0.1 -U dtc -d dtc_test; do sleep 2; done
DJANGO_SETTINGS_MODULE=website.settings.test_postgres PUBLIC_MEDIA_STORE_BACKEND=memory \
  uv run --frozen python manage.py test courses.tests.test_cmp_history_reconciliation \
  --noinput --parallel 1
docker rm -f dtc-cmp-recon-pg
```

Remove the container after a failed run too.

## Not exercised here

* Nothing has been run against a real snapshot or production. The row lock is a no-op on SQLite
  and takes real locks on PostgreSQL; the suite passes on both engines, but two writers
  contending for one row is not exercised, only the serial path.
* Which snapshot production is bound to is the operator's to confirm from the binding row;
  `baseline_matches_binding` reports it.
* The replaced values are not copied anywhere: they are exactly the previous snapshot's, whose
  SHA-256 the manifest records, so that file is the record of the originals. Keep it.
* No capacity check. A value longer than its column (`status` is 16 characters, the link columns
  200) raises a database error: the apply stops, the whole transaction rolls back and nothing is
  written, but the error names the column type only, not the table or row. Plan again without
  that table (`--table`) and decide its rows by hand.
