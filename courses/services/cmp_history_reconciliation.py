"""Read-only readiness plan for already-claimed, still-mutable CMP history.

``import_cmp_learner_history`` skips every source id that already has a
``CmpHistoryClaim`` -- including on ``--rescan-source``.  That is right for the
first load and wrong for a final snapshot: answers, submissions, peer reviews
and registration state keep changing in CMP until the freeze, and a claimed row
never sees the change.

This module decides, **without writing anything**, what a guarded update would
have to do.  It is a three-way compare per claimed source row:

* ``old``    -- the row as the *previous* (already imported) snapshot holds it;
* ``new``    -- the row as the *final* snapshot holds it;
* ``target`` -- the target row the claim points at, as it is right now.

Both snapshot rows go through the importer's own ``TablePlan.build``, so the
compared fields are exactly the columns the importer would write.  Columns the
importer never maps -- provider tokens, ``email_confirmation_token`` and the
rest of the confirmation machinery, anything outside ``TABLE_ORDER`` -- are
never compared, hashed or reported.  Rows that resolve to an excluded cohort
(legacy AISL) are counted under their unresolved bucket and never examined.

Per changed field (``old != new``):

``safe_update``      target still equals ``old``: nobody touched it natively;
``already_applied``  target already equals ``new``: nothing to do;
``conflict``         target equals neither: a native edit newer than the old
                     snapshot.  Never overwritten; reported for an operator.

Per claimed row:

``source_deleted``   claimed id absent from the final snapshot.  Never deleted
                     here -- see :data:`DELETE_POLICY`.
``target_missing``   claim points at a pk that no longer exists.
``no_baseline``      claimed id absent from the old snapshot, so no ``old``
                     exists; compared against ``new`` only and never a
                     ``safe_update``.

Output carries counts, field *names*, source ids and target ids -- never a
field value.  The optional manifest holds per-field HMAC-SHA256 digests keyed by
a per-run random salt stored in the manifest itself: enough for a later guarded
apply to prove "target still equals the digest I reviewed" without the file
containing learner data.  Treat the manifest as private anyway: low-entropy
values (booleans, small integers) can be brute-forced from digest plus salt.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from accounts.services.cmp_learner_import import (
    _assert_forbidden_tables_untouched,
    _readonly,
)
from courses.services.cmp_learner_history_import import (
    FORBIDDEN_TABLES,
    READ_TABLES,
    TABLE_ORDER,
    TABLE_PLANS,
    CmpHistoryClaims,
    CmpHistoryImportError,
    Resolution,
    TablePlan,
    _build_resolution,
    _Unresolved,
)

__all__ = [
    "DELETE_POLICY",
    "MANIFEST_VERSION",
    "MUTABLE_TABLES",
    "ReconciliationReport",
    "TableReconciliation",
    "plan_reconciliation",
    "write_manifest",
]

MANIFEST_VERSION = 1
CHUNK = 400  # stays under SQLite's 999-variable limit

# Tables whose rows are edited by learners after the first import.  Derived
# tables (scores, Wrapped statistics) are recomputed, not hand-edited, so they
# are opt-in rather than default.
MUTABLE_TABLES: tuple[str, ...] = (
    "courses_courseregistration",
    "courses_submission",
    "courses_answer",
    "courses_projectsubmission",
    "courses_peerreview",
)

# Fields that identify a row rather than describe it.  A change here means the
# source row now points somewhere else; that is never a field update.
IDENTITY_FIELDS = frozenset({"id"})

DELETE_POLICY = (
    "A claimed source id absent from the final snapshot is reported as "
    "source_deleted and left exactly as it is: no row, claim, or progress "
    "entry is removed or edited. The operator decides per table between "
    "'keep as historical record' (default, lossless) and a separately "
    "reviewed, per-id soft action. This tool has no delete code path."
)


@dataclass(slots=True)
class TableReconciliation:
    table: str
    source_total_new: int = 0
    claimed: int = 0
    unchanged: int = 0
    unclaimed_in_new: int = 0
    unresolved: Counter = field(default_factory=Counter)
    source_deleted: list[int] = field(default_factory=list)
    target_missing: list[int] = field(default_factory=list)
    no_baseline: int = 0
    # field name -> Counter of safe_update / already_applied / conflict
    field_outcomes: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    # row-level: safe_update (every changed field safe), already_applied, conflict, mixed
    row_outcomes: Counter = field(default_factory=Counter)
    # (source_id, target_id, {field: (outcome, old_digest, new_digest, target_digest)})
    entries: list[tuple[int, int, dict[str, tuple[str, str | None, str, str]]]] = field(
        default_factory=list
    )

    def as_dict(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "source_total_new": self.source_total_new,
            "claimed": self.claimed,
            "unchanged": self.unchanged,
            "changed_rows": sum(self.row_outcomes.values()),
            "row_outcomes": dict(sorted(self.row_outcomes.items())),
            "field_outcomes": {
                name: dict(sorted(counts.items()))
                for name, counts in sorted(self.field_outcomes.items())
            },
            "unclaimed_in_new": self.unclaimed_in_new,
            "no_baseline": self.no_baseline,
            "source_deleted": len(self.source_deleted),
            "target_missing": len(self.target_missing),
            "unresolved": dict(sorted(self.unresolved.items())),
        }


@dataclass(slots=True)
class ReconciliationReport:
    tables: list[TableReconciliation]
    applied: bool = False  # always False: this module has no write path

    def summary(self) -> dict[str, Any]:
        return {
            "applied": False,
            "delete_policy": DELETE_POLICY,
            "tables": [table.as_dict() for table in self.tables],
            "conflicts_total": sum(t.row_outcomes.get("conflict", 0) for t in self.tables)
            + sum(t.row_outcomes.get("mixed", 0) for t in self.tables),
            "safe_update_rows_total": sum(
                t.row_outcomes.get("safe_update", 0) for t in self.tables
            ),
            "ready": not any(
                t.row_outcomes.get("conflict", 0)
                or t.row_outcomes.get("mixed", 0)
                or t.target_missing
                for t in self.tables
            ),
        }


def _digest(salt: bytes, value: Any) -> str:
    return hmac.new(salt, repr(value).encode(), hashlib.sha256).hexdigest()


def _concrete_fields(plan: TablePlan) -> list[str]:
    """The attnames the importer writes; ``pk`` and identity excluded."""

    return [
        f.attname
        for f in plan.model._meta.concrete_fields
        if not f.primary_key and f.attname not in IDENTITY_FIELDS
    ]


def _fetch(connection: sqlite3.Connection, table: str, ids: list[int]) -> dict[int, Any]:
    if table not in READ_TABLES:  # pragma: no cover - code-shape guard
        raise CmpHistoryImportError("table-not-in-this-import")
    found: dict[int, Any] = {}
    for start in range(0, len(ids), CHUNK):
        part = ids[start : start + CHUNK]
        marks = ",".join("?" * len(part))
        for row in connection.execute(
            f"select * from {table} where id in ({marks})",  # noqa: S608
            part,
        ):
            found[int(row["id"])] = row
    return found


def _values(plan: TablePlan, row: Any, resolution: Resolution, names: list[str]):
    instance = plan.build(row, resolution)
    return {name: getattr(instance, name) for name in names}


def _reconcile_table(
    plan: TablePlan,
    old: sqlite3.Connection,
    new: sqlite3.Connection,
    resolution: Resolution,
    claimed: Mapping[int, int],
    salt: bytes,
    batch_size: int,
) -> TableReconciliation:
    report = TableReconciliation(table=plan.table)
    names = _concrete_fields(plan)
    new_ids = [int(r[0]) for r in new.execute(f"select id from {plan.table} order by id")]  # noqa: S608
    report.source_total_new = len(new_ids)
    new_set = set(new_ids)
    report.source_deleted = sorted(set(claimed) - new_set)
    report.unclaimed_in_new = sum(1 for i in new_ids if i not in claimed)
    present = [i for i in new_ids if i in claimed]
    report.claimed = len(claimed)

    for start in range(0, len(present), batch_size):
        ids = present[start : start + batch_size]
        new_rows = _fetch(new, plan.table, ids)
        old_rows = _fetch(old, plan.table, ids)
        pending: list[tuple[int, int, dict[str, Any], dict[str, Any] | None]] = []
        for source_id in ids:
            try:
                new_values = _values(plan, new_rows[source_id], resolution, names)
            except _Unresolved as gap:
                report.unresolved[gap.bucket] += 1
                continue
            old_values: dict[str, Any] | None = None
            if source_id in old_rows:
                try:
                    old_values = _values(plan, old_rows[source_id], resolution, names)
                except _Unresolved:
                    old_values = None
            if old_values is None:
                report.no_baseline += 1
            elif old_values == new_values:
                report.unchanged += 1
                continue
            pending.append((source_id, claimed[source_id], new_values, old_values))
        if not pending:
            continue
        targets = {
            row["pk"]: row
            for row in plan.model.objects.filter(pk__in=[p[1] for p in pending]).values(
                "pk", *names
            )
        }
        for source_id, target_id, new_values, old_values in pending:
            target = targets.get(target_id)
            if target is None:
                report.target_missing.append(source_id)
                continue
            fields: dict[str, tuple[str, str | None, str, str]] = {}
            for name in names:
                n, t = new_values[name], target[name]
                o = old_values[name] if old_values is not None else None
                if old_values is not None and o == n:
                    continue  # field did not change in the source
                if old_values is None and t == n:
                    continue  # nothing known to change
                if t == n:
                    outcome = "already_applied"
                elif old_values is not None and t == o:
                    outcome = "safe_update"
                else:
                    outcome = "conflict"
                report.field_outcomes[name][outcome] += 1
                fields[name] = (
                    outcome,
                    None if old_values is None else _digest(salt, o),
                    _digest(salt, n),
                    _digest(salt, t),
                )
            if not fields:
                report.unchanged += 1
                continue
            kinds = {v[0] for v in fields.values()}
            if kinds == {"safe_update"}:
                row_kind = "safe_update"
            elif kinds == {"already_applied"}:
                row_kind = "already_applied"
            elif kinds == {"conflict"}:
                row_kind = "conflict"
            else:
                row_kind = "mixed"
            report.row_outcomes[row_kind] += 1
            report.entries.append((source_id, target_id, fields))
    return report


def plan_reconciliation(
    old_source: Path,
    new_source: Path,
    *,
    user_claims: Mapping[int, int],
    tables: Iterable[str] | None = None,
    family_slug_overrides: Mapping[str, str] = MappingProxyType({}),
    cohort_slug_overrides: Mapping[str, str] = MappingProxyType({}),
    batch_size: int = 2000,
    salt: bytes | None = None,
) -> tuple[ReconciliationReport, bytes]:
    """Compute the plan.  Opens both snapshots read-only; writes nothing.

    Returns the report and the salt its digests were keyed with.
    """

    _assert_forbidden_tables_untouched(
        READ_TABLES, FORBIDDEN_TABLES, error_cls=CmpHistoryImportError
    )
    wanted = list(tables) if tables is not None else list(MUTABLE_TABLES)
    if set(wanted) - set(TABLE_ORDER):
        raise CmpHistoryImportError("table-not-in-this-import")
    salt = salt or secrets.token_bytes(16)
    claims = CmpHistoryClaims.load()
    old = _readonly(old_source, error_cls=CmpHistoryImportError)
    new = _readonly(new_source, error_cls=CmpHistoryImportError)
    try:
        resolution = _build_resolution(
            new,
            users=dict(user_claims),
            claims=claims,
            family_slug_overrides=family_slug_overrides,
            cohort_slug_overrides=cohort_slug_overrides,
        )
        reports = [
            _reconcile_table(plan, old, new, resolution, claims.table(plan.table), salt, batch_size)
            for plan in TABLE_PLANS
            if plan.table in wanted
        ]
    finally:
        old.close()
        new.close()
    return ReconciliationReport(tables=reports), salt


def write_manifest(report: ReconciliationReport, salt: bytes, path: Path) -> None:
    """Write the per-id review manifest, exclusively, mode 0600.

    Refuses to overwrite.  Contains ids, field names, outcomes and salted
    digests -- no values.  Keep it on the host that holds the snapshots.
    """

    payload = {
        "version": MANIFEST_VERSION,
        "salt_hex": salt.hex(),
        "tables": {
            t.table: {
                "entries": [
                    {"source_id": s, "target_id": tid, "fields": f} for s, tid, f in t.entries
                ],
                "source_deleted": t.source_deleted,
                "target_missing": t.target_missing,
            }
            for t in report.tables
        },
    }
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(payload, handle, sort_keys=True)
