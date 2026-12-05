"""Guarded reconciliation of already-claimed CMP history against a final snapshot.

``import_cmp_learner_history`` skips every source id that already has a
``CmpHistoryClaim`` -- including on ``--rescan-source``.  That is right for the
first load and wrong for a final snapshot: answers, submissions, peer reviews
and registration state keep changing in CMP until the freeze, and a claimed row
never sees the change.  This module closes that gap for *edits*.  Rows new to
the final snapshot stay with the normal importer.

Two steps, both computed live from the snapshots and from the target database:

**Plan** (:func:`plan_reconciliation`) writes nothing.  Per claimed source id it
is a three-way compare:

* ``old``    -- the row as the *previous* (already imported) snapshot holds it;
* ``new``    -- the row as the *final* snapshot holds it;
* ``target`` -- the row the claim points at, as it is right now.

Both snapshot rows go through the importer's own ``TablePlan.build``, so the
compared values are exactly the columns the importer would write -- and only the
columns in :data:`TRUSTED_FIELDS` are ever compared, hashed or written.  Never a
primary key or a parent: those are :data:`IDENTITY_FIELDS`, and a change there is
a re-pointing, reported and never applied.  Never a confirmation secret or an
OAuth/provider token: the importer does not map them, so neither does this.

Per changed field (``old != new``):

``safe_update``      target still equals ``old``: nobody touched it natively;
``already_applied``  target already equals ``new``: nothing to do;
``conflict``         target equals neither: a native edit newer than the old
                     snapshot.  Never overwritten; reported for an operator;
``alias_conflict``   two CMP source rows are claimed onto one target row and now
                     disagree about the field.  Never written.

Per claimed row:

``identity_changed`` a parent or natural-key column moved between the snapshots.
                     Never a field update.
``source_deleted``   claimed id absent from the final snapshot.  Never deleted
                     here -- see :data:`DELETE_POLICY`.
``target_missing``   claim points at a pk that no longer exists.
``no_baseline``      claimed id absent from the old snapshot, so no ``old``
                     exists; compared against ``new`` only and never a
                     ``safe_update``.

A row whose parent does not resolve is counted under its unresolved bucket and
never examined.  That is where the excluded legacy cohorts and the test campaign
land: nothing of theirs was imported, so nothing of theirs is reconciled.

**Apply** (:func:`apply_reconciliation`) consumes the reviewed manifest.  Before
touching anything it re-hashes both snapshots against the SHAs the manifest
records, checks that this is still the database that was planned against, that
the importer binding has not moved and that every claim the manifest relies on
still maps to the same row, and rebuilds each candidate's ``old`` and ``new``
values to prove they still digest to what was reviewed.  Then, inside one
transaction and per row: lock the target, prove every field still digests to the
reviewed target value, and write the ``safe_update`` fields with
``QuerySet.update`` -- no ``save()``, no signals, no email.  A row that moved
after planning is left whole and reported.  A replay finds every row already
applied and writes nothing.

Privacy: every report carries counts, field *names* and bounded codes.  Source
and target ids appear only in the manifest, which is created exclusively, mode
0600, and holds ids, field names, outcomes and per-field HMAC-SHA256 digests keyed
by a per-run random salt stored beside them -- never a value.  Treat it as
private anyway: low-entropy values (booleans, small integers) can be
brute-forced from digest plus salt.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, NoReturn, TypeGuard, cast

from django.db import models, transaction

from accounts.services.cmp_learner_import import (
    _assert_forbidden_tables_untouched,
    _readonly,
    _source_digest,
    _suppress_outbound_notifications,
)
from courses.models import CmpHistoryImportBinding
from courses.services.cmp_learner_history_import import (
    BINDING_KIND,
    FORBIDDEN_TABLES,
    READ_TABLES,
    TABLE_ORDER,
    TABLE_PLANS,
    CmpHistoryClaims,
    CmpHistoryImportError,
    Resolution,
    TablePlan,
    _build_resolution,
    _existing_user_claims,
    _Unresolved,
)

__all__ = [
    "DELETE_POLICY",
    "IDENTITY_FIELDS",
    "MANIFEST_VERSION",
    "TRUSTED_FIELDS",
    "ApplyReport",
    "ReconciliationReport",
    "apply_reconciliation",
    "plan_reconciliation",
    "write_manifest",
]

MANIFEST_VERSION = 2
CHUNK = 400  # stays under SQLite's 999-variable limit

OUTCOMES = ("safe_update", "already_applied", "conflict", "alias_conflict", "identity_changed")

# The descriptive columns this module may compare and write, per source table:
# exactly what the importer's ``TablePlan.build`` assigns, minus identity.
# ``courses.tests.test_cmp_history_reconciliation`` pins both directions against
# the builder, so an importer mapping cannot appear without a reviewer seeing it
# named here.  Everything else on the model -- ``email_confirmation_token`` and
# its send bookkeeping, ``referred_by``, a project ``description``, a review's
# native ``criteria_scores`` -- belongs to the running application.
TRUSTED_FIELDS: dict[str, tuple[str, ...]] = {
    "courses_courseregistration": (
        "email",
        "name",
        "company_name",
        "country",
        "region",
        "role",
        "comment",
        "accepted_newsletter",
        "created_at",
        "updated_at",
        "ukraine_region",
        "years_experience",
        "experience",
        "linkedin_url",
        "github_url",
        "status",
        "source",
        "motivation",
        "accepted_nebius_sharing",
        "email_confirmed",
        "prereq_python",
        "prereq_docker",
        "prereq_cli",
        "prereq_http_apis",
        "email_confirmation_confirmed_at",
        "auto_approved_at",
    ),
    "courses_enrollment": (
        "enrollment_date",
        "display_name",
        "display_on_leaderboard",
        "display_public_profile",
        "position_on_leaderboard",
        "certificate_name",
        "total_score",
        "certificate_url",
        "disable_learning_in_public",
    ),
    "courses_submission": (
        "homework_link",
        "learning_in_public_links",
        "time_spent_lectures",
        "time_spent_homework",
        "problems_comments",
        "faq_contribution",
        "faq_contribution_url",
        "submitted_at",
        "questions_score",
        "faq_score",
        "learning_in_public_score",
        "total_score",
    ),
    "courses_answer": ("answer_text", "is_correct"),
    "courses_projectsubmission": (
        "github_link",
        "commit_id",
        "learning_in_public_links",
        "faq_contribution",
        "faq_contribution_url",
        "time_spent",
        "problems_comments",
        "submitted_at",
        "project_score",
        "project_faq_score",
        "project_learning_in_public_score",
        "peer_review_score",
        "peer_review_learning_in_public_score",
        "total_score",
        "reviewed_enough_peers",
        "passed",
        "volunteer_review_only",
    ),
    "courses_peerreview": (
        "note_to_peer",
        "learning_in_public_links",
        "time_spent_reviewing",
        "problems_comments",
        "optional",
        "submitted_at",
        "state",
    ),
    "courses_criteriaresponse": ("answer",),
    "courses_projectevaluationscore": ("score",),
    "courses_userwrappedstatistics": (
        "total_points",
        "total_hours",
        "homework_count",
        "project_count",
        "peer_reviews_given",
        "learning_in_public_count",
        "faq_contributions_count",
        "certificates_earned",
        "courses",
        "rank",
        "display_name",
        "calculated_at",
    ),
}

# Columns that identify a row rather than describe it: its parents and the
# natural key the importer attaches by.  A change between the two snapshots means
# the source row now points somewhere else; that is reported and never applied.
IDENTITY_FIELDS: dict[str, tuple[str, ...]] = {
    "courses_courseregistration": ("campaign_id", "course_id", "user_id", "email_normalized"),
    "courses_enrollment": ("student_id", "course_id"),
    "courses_submission": ("homework_id", "student_id", "enrollment_id"),
    "courses_answer": ("submission_id", "question_id"),
    "courses_projectsubmission": ("project_id", "student_id", "enrollment_id"),
    "courses_peerreview": ("submission_under_evaluation_id", "reviewer_id"),
    "courses_criteriaresponse": ("review_id", "criteria_id"),
    "courses_projectevaluationscore": ("submission_id", "review_criteria_id"),
    "courses_userwrappedstatistics": ("wrapped_id", "user_id"),
}

DELETE_POLICY = (
    "A claimed source id absent from the final snapshot is reported as "
    "source_deleted and left exactly as it is: no row, claim, or progress "
    "entry is removed or edited. The operator decides per table between "
    "'keep as historical record' (default, lossless) and a separately "
    "reviewed, per-id soft action. This tool has no delete code path."
)


def _refuse(code: str) -> NoReturn:
    raise CmpHistoryImportError(code)


def _canonical(value: Any) -> str:
    """A stable text for a value.  JSON is keyed canonically because PostgreSQL's
    ``jsonb`` does not keep key order and SQLite's text does."""

    if isinstance(value, dict | list):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), default=repr)
    return repr(value)


def _digest(salt: bytes, value: Any) -> str:
    return hmac.new(salt, _canonical(value).encode(), hashlib.sha256).hexdigest()


@dataclass(slots=True)
class Entry:
    """One changed claimed row: which fields, and what a write would mean.

    ``fields`` maps a field name to ``(outcome, old digest, new digest, target
    digest)``; the old digest is ``None`` for a row with no baseline.
    ``old_digest`` and ``new_digest`` cover the row's trusted values as a whole,
    so an apply can prove it rebuilt exactly the rows that were reviewed.
    """

    table: str
    source_id: int
    target_id: int
    kind: str
    old_digest: str | None
    new_digest: str
    fields: dict[str, tuple[str, str | None, str, str]]


@dataclass(slots=True)
class TableReconciliation:
    table: str
    source_total_new: int = 0
    claimed: int = 0
    unchanged: int = 0
    unclaimed_in_new: int = 0
    no_baseline: int = 0
    unresolved: Counter[str] = field(default_factory=Counter)
    source_deleted: list[int] = field(default_factory=list)
    target_missing: list[int] = field(default_factory=list)
    field_outcomes: dict[str, Counter[str]] = field(
        default_factory=lambda: defaultdict[str, Counter[str]](Counter)
    )
    row_outcomes: Counter[str] = field(default_factory=Counter)
    entries: list[Entry] = field(default_factory=list)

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
    # SHA-256 of the final and the previous snapshot, and of the export the
    # history importer is currently bound to.  File digests, never a value.
    source_sha256: str
    baseline_sha256: str
    binding_sha256: str | None
    # This database's identity, as the history importer's binding records it.
    target_uuid: str | None
    applied: bool = False  # always False: planning has no write path

    def summary(self) -> dict[str, Any]:
        blocking = ("conflict", "mixed", "identity_changed")
        return {
            "applied": False,
            "delete_policy": DELETE_POLICY,
            "source_sha256": self.source_sha256,
            "baseline_sha256": self.baseline_sha256,
            # Advisory: when false, rows the importer claimed from another
            # snapshot read as no_baseline or conflict here.  Never a refusal.
            "baseline_matches_binding": self.binding_sha256 == self.baseline_sha256,
            "tables": [table.as_dict() for table in self.tables],
            "conflicts_total": sum(
                table.row_outcomes.get(kind, 0) for table in self.tables for kind in blocking
            ),
            "safe_update_rows_total": sum(
                table.row_outcomes.get("safe_update", 0) for table in self.tables
            ),
            "ready": not any(
                any(table.row_outcomes.get(kind, 0) for kind in blocking) or table.target_missing
                for table in self.tables
            ),
        }


@dataclass(slots=True)
class TableApply:
    table: str
    candidates: int = 0  # reviewed as pure safe_update
    applied_rows: int = 0
    applied_fields: int = 0
    already_applied: int = 0  # the target equals ``new`` by the time we get there
    drifted: int = 0  # the target moved after planning; left whole
    target_missing: int = 0
    skipped: Counter[str] = field(default_factory=Counter)  # by reviewed kind

    def as_dict(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "candidates": self.candidates,
            "applied_rows": self.applied_rows,
            "applied_fields": self.applied_fields,
            "already_applied": self.already_applied,
            "drifted": self.drifted,
            "target_missing": self.target_missing,
            "skipped_reviewed": dict(sorted(self.skipped.items())),
        }


@dataclass(slots=True)
class ApplyReport:
    tables: list[TableApply]
    applied: bool = True

    def summary(self) -> dict[str, Any]:
        return {
            "applied": True,
            "tables": [table.as_dict() for table in self.tables],
            "applied_rows_total": sum(table.applied_rows for table in self.tables),
            "applied_fields_total": sum(table.applied_fields for table in self.tables),
            "already_applied_total": sum(table.already_applied for table in self.tables),
            # A row the plan called safe that is no longer: a native change made
            # after planning.  Nothing was written for it; re-plan to see it.
            "drifted_total": sum(table.drifted for table in self.tables),
        }


def _refuse_sidecars(path: Path) -> None:
    """Require one standalone SQLite file, not a live WAL-backed database.

    Hashing only the main file while SQLite reads committed pages from a WAL
    would validate different bytes from the ones supplying the values.
    """

    if any(Path(f"{path}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")):
        _refuse("source-not-standalone")


def _check_snapshot(path: Path, expected: str, code: str) -> None:
    _refuse_sidecars(path)
    if _source_digest(path, error_cls=CmpHistoryImportError) != expected:
        _refuse(code)


def _binding() -> tuple[str | None, str | None]:
    """The history importer's bound source digest, and this database's UUID."""

    row = (
        CmpHistoryImportBinding.objects.filter(kind=BINDING_KIND)
        .values_list("source_sha256", "target_uuid")
        .first()
    )
    if row is None:
        return None, None
    return row[0], str(row[1])


def _manager(model: type[models.Model]) -> models.Manager[Any]:
    """A table's default manager.  ``TablePlan.model`` is typed as the base
    class, where the ``objects`` descriptor does not resolve for a type checker."""

    return cast("models.Manager[Any]", model._default_manager)


def _fetch(connection: sqlite3.Connection, table: str, ids: list[int]) -> dict[int, Any]:
    if table not in READ_TABLES:  # pragma: no cover - code-shape guard
        _refuse("table-not-in-this-import")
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


def _built(plan: TablePlan, row: Any, resolution: Resolution) -> tuple[Any, Any]:
    """The row as the importer would write it, read through ``TablePlan.build``:
    its trusted values and its identity values, from one build."""

    instance = plan.build(row, resolution)
    return (
        {name: getattr(instance, name) for name in TRUSTED_FIELDS[plan.table]},
        {name: getattr(instance, name) for name in IDENTITY_FIELDS[plan.table]},
    )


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
    names = TRUSTED_FIELDS[plan.table]
    identity = IDENTITY_FIELDS[plan.table]
    new_ids = [
        int(r[0])
        for r in new.execute(f"select id from {plan.table} order by id")  # noqa: S608
    ]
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
        # (source_id, new values, old values -- None when there is no baseline)
        pending: list[tuple[int, dict[str, Any], dict[str, Any] | None]] = []
        # (source_id, {identity column: (old, new)}, new values, old values)
        moved: list[tuple[int, dict[str, tuple[Any, Any]], dict[str, Any], dict[str, Any]]] = []
        for source_id in ids:
            try:
                new_values, new_identity = _built(plan, new_rows[source_id], resolution)
                old_values, old_identity = None, None
                if source_id in old_rows:
                    try:
                        old_values, old_identity = _built(plan, old_rows[source_id], resolution)
                    except _Unresolved:
                        old_values, old_identity = None, None
            except _Unresolved as gap:
                report.unresolved[gap.bucket] += 1
                continue
            if old_values is None or old_identity is None:
                # No baseline: nothing is known to have changed, so nothing here
                # is ever a safe_update.
                report.no_baseline += 1
            elif old_identity != new_identity:
                moved.append(
                    (
                        source_id,
                        {
                            name: (old_identity[name], new_identity[name])
                            for name in identity
                            if old_identity[name] != new_identity[name]
                        },
                        new_values,
                        old_values,
                    )
                )
                continue
            elif old_values == new_values:
                report.unchanged += 1
                continue
            pending.append((source_id, new_values, old_values))
        if not pending and not moved:
            continue
        target_ids = {claimed[source_id] for source_id, _new, _old in pending}
        target_ids.update(claimed[source_id] for source_id, _changes, _new, _old in moved)
        targets = {
            row["pk"]: row
            for row in _manager(plan.model)
            .filter(pk__in=target_ids)
            .values("pk", *names, *identity)
        }
        for source_id, changes, new_values, old_values in moved:
            target = targets.get(claimed[source_id])
            if target is None:
                report.target_missing.append(source_id)
                continue
            report.entries.append(
                Entry(
                    table=plan.table,
                    source_id=source_id,
                    target_id=claimed[source_id],
                    kind="identity_changed",
                    old_digest=_digest(salt, old_values),
                    new_digest=_digest(salt, new_values),
                    fields={
                        name: (
                            "identity_changed",
                            _digest(salt, was),
                            _digest(salt, now),
                            _digest(salt, target[name]),
                        )
                        for name, (was, now) in changes.items()
                    },
                )
            )
        for source_id, new_values, old_values in pending:
            target = targets.get(claimed[source_id])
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
                fields[name] = (
                    outcome,
                    None if old_values is None else _digest(salt, o),
                    _digest(salt, n),
                    _digest(salt, t),
                )
            if not fields:
                report.unchanged += 1
                continue
            report.entries.append(
                Entry(
                    table=plan.table,
                    source_id=source_id,
                    target_id=claimed[source_id],
                    kind="",
                    old_digest=None if old_values is None else _digest(salt, old_values),
                    new_digest=_digest(salt, new_values),
                    fields=fields,
                )
            )
    _settle(report)
    return report


def _settle(report: TableReconciliation) -> None:
    """Mark alias conflicts, then name each row and count every outcome."""

    by_target: dict[int, list[Entry]] = defaultdict(list)
    for entry in report.entries:
        by_target[entry.target_id].append(entry)
    for entries in by_target.values():
        if len(entries) < 2:
            continue
        # Two CMP rows collapsed onto one target by the importer's natural key.
        # Where they now disagree about a field, neither is applied.
        for name in set().union(*(entry.fields for entry in entries)):
            holders = [entry for entry in entries if name in entry.fields]
            if len({entry.fields[name][2] for entry in holders}) < 2:
                continue
            for entry in holders:
                _outcome, was, now, target = entry.fields[name]
                entry.fields[name] = ("alias_conflict", was, now, target)

    for entry in report.entries:
        kinds = {value[0] for value in entry.fields.values()}
        if entry.kind != "identity_changed":
            if kinds == {"safe_update"}:
                entry.kind = "safe_update"
            elif kinds == {"already_applied"}:
                entry.kind = "already_applied"
            elif kinds <= {"conflict", "alias_conflict"}:
                entry.kind = "conflict"
            else:
                entry.kind = "mixed"
        report.row_outcomes[entry.kind] += 1
        for name, (outcome, _was, _now, _target) in entry.fields.items():
            report.field_outcomes[name][outcome] += 1


@contextmanager
def _snapshots(
    old_source: Path,
    new_source: Path,
    *,
    user_claims: Mapping[int, int],
    claims: CmpHistoryClaims,
    family_slug_overrides: Mapping[str, str],
    cohort_slug_overrides: Mapping[str, str],
) -> Iterator[tuple[sqlite3.Connection, sqlite3.Connection, Resolution]]:
    """Open both snapshots read-only and resolve against the *final* one.

    The resolution is built exactly as the importer builds it -- alias overrides
    included -- so a row this module can name is a row the importer could write.
    """

    old = _readonly(old_source, error_cls=CmpHistoryImportError)
    try:
        new = _readonly(new_source, error_cls=CmpHistoryImportError)
        try:
            yield (
                old,
                new,
                _build_resolution(
                    new,
                    users=_existing_user_claims(user_claims),
                    claims=claims,
                    family_slug_overrides=family_slug_overrides,
                    cohort_slug_overrides=cohort_slug_overrides,
                ),
            )
        finally:
            new.close()
    finally:
        old.close()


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

    Every table the history importer owns is compared unless ``tables`` narrows
    it.  Returns the report and the salt its digests were keyed with.
    """

    _assert_forbidden_tables_untouched(
        READ_TABLES, FORBIDDEN_TABLES, error_cls=CmpHistoryImportError
    )
    wanted = list(tables) if tables is not None else list(TABLE_ORDER)
    if set(wanted) - set(TABLE_ORDER):
        _refuse("table-not-in-this-import")
    salt = salt or secrets.token_bytes(16)
    _refuse_sidecars(old_source)
    _refuse_sidecars(new_source)
    baseline_sha256 = _source_digest(old_source, error_cls=CmpHistoryImportError)
    source_sha256 = _source_digest(new_source, error_cls=CmpHistoryImportError)
    claims = CmpHistoryClaims.load()
    with _snapshots(
        old_source,
        new_source,
        user_claims=user_claims,
        claims=claims,
        family_slug_overrides=family_slug_overrides,
        cohort_slug_overrides=cohort_slug_overrides,
    ) as (old, new, resolution):
        reports = [
            _reconcile_table(plan, old, new, resolution, claims.table(plan.table), salt, batch_size)
            for plan in TABLE_PLANS
            if plan.table in wanted
        ]
    binding_sha256, target_uuid = _binding()
    report = ReconciliationReport(
        tables=reports,
        source_sha256=source_sha256,
        baseline_sha256=baseline_sha256,
        binding_sha256=binding_sha256,
        target_uuid=target_uuid,
    )
    return report, salt


def write_manifest(report: ReconciliationReport, salt: bytes, path: Path) -> None:
    """Write the per-id review manifest, exclusively, mode 0600.

    Refuses to overwrite.  Contains ids, field names, outcomes and salted
    digests -- no values.  Keep it on the host that holds the snapshots.
    """

    payload = {
        "version": MANIFEST_VERSION,
        "salt_hex": salt.hex(),
        "source_sha256": report.source_sha256,
        "baseline_sha256": report.baseline_sha256,
        "binding_source_sha256": report.binding_sha256,
        "target_uuid": report.target_uuid,
        "tables": {
            table.table: {
                "entries": [
                    {
                        "source_id": entry.source_id,
                        "target_id": entry.target_id,
                        "kind": entry.kind,
                        "row": [entry.old_digest, entry.new_digest],
                        "fields": {name: list(value) for name, value in entry.fields.items()},
                    }
                    for entry in table.entries
                ],
                "source_deleted": table.source_deleted,
                "target_missing": table.target_missing,
            }
            for table in report.tables
        },
    }
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(payload, handle, sort_keys=True)


def _is_digest(value: Any) -> bool:
    """A SHA-256 or HMAC-SHA256 hex digest: 64 lowercase hex characters."""

    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _is_id(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass(slots=True)
class _Manifest:
    salt: bytes
    source_sha256: str
    baseline_sha256: str
    binding_sha256: str | None
    target_uuid: str | None
    entries: list[Entry]


def _read_manifest(path: Path) -> _Manifest:
    """Load and fully validate a reviewed manifest, refusing anything else."""

    try:
        payload = json.loads(path.read_text())
    except (OSError, ValueError):
        _refuse("manifest-unreadable")
    if not isinstance(payload, dict) or payload.get("version") != MANIFEST_VERSION:
        _refuse("manifest-version-unsupported")
    binding = payload.get("binding_source_sha256")
    target_uuid = payload.get("target_uuid")
    tables = payload.get("tables")
    if (
        not _is_digest(payload.get("source_sha256"))
        or not _is_digest(payload.get("baseline_sha256"))
        or (binding is not None and not _is_digest(binding))
        or not isinstance(target_uuid, str | None)
        or not isinstance(payload.get("salt_hex"), str)
        or not isinstance(tables, dict)
    ):
        _refuse("manifest-invalid")
    try:
        salt = bytes.fromhex(payload["salt_hex"])
    except ValueError:
        _refuse("manifest-invalid")
    if not salt:
        _refuse("manifest-invalid")
    entries: list[Entry] = []
    for table, body in tables.items():
        if table not in TRUSTED_FIELDS or not isinstance(body, dict):
            _refuse("manifest-invalid")
        known = set(TRUSTED_FIELDS[table]) | set(IDENTITY_FIELDS[table])
        for item in body.get("entries", []):
            if not isinstance(item, dict) or not isinstance(item.get("fields"), dict):
                _refuse("manifest-invalid")
            row = item.get("row")
            if (
                not isinstance(row, list)
                or len(row) != 2
                or not _is_digest(row[1])
                or not (row[0] is None or _is_digest(row[0]))
            ):
                _refuse("manifest-invalid")
            fields: dict[str, tuple[str, str | None, str, str]] = {}
            for name, value in item["fields"].items():
                if (
                    name not in known
                    or not isinstance(value, list)
                    or len(value) != 4
                    or value[0] not in OUTCOMES
                    or (value[1] is not None and not _is_digest(value[1]))
                    or not all(_is_digest(part) for part in value[2:])
                ):
                    _refuse("manifest-invalid")
                fields[name] = (value[0], value[1], value[2], value[3])
            source_id, target_id, kind = (
                item.get("source_id"),
                item.get("target_id"),
                item.get("kind"),
            )
            if not _is_id(source_id) or not _is_id(target_id) or kind not in (*OUTCOMES, "mixed"):
                _refuse("manifest-invalid")
            if not fields:
                _refuse("manifest-invalid")
            if kind == "safe_update" and not all(
                # What safe_update means, checked rather than trusted: the
                # reviewed target value is the baseline value.  ``_rebuild``
                # then proves the baseline against the snapshot itself, so a
                # hand-edited manifest cannot aim a write at a native edit.
                value[0] == "safe_update"
                and value[1] is not None
                and value[1] == value[3] != value[2]
                for value in fields.values()
            ):
                _refuse("manifest-invalid")
            entries.append(Entry(table, source_id, target_id, str(kind), row[0], row[1], fields))
    return _Manifest(
        salt=salt,
        source_sha256=payload["source_sha256"],
        baseline_sha256=payload["baseline_sha256"],
        binding_sha256=binding,
        target_uuid=target_uuid,
        entries=entries,
    )


@dataclass(slots=True)
class _Write:
    model: type[models.Model]
    entry: Entry
    values: dict[str, Any]  # field name -> the final snapshot's value


def _rebuild(
    old_source: Path,
    new_source: Path,
    candidates: list[Entry],
    *,
    user_claims: Mapping[int, int],
    claims: CmpHistoryClaims,
    family_slug_overrides: Mapping[str, str],
    cohort_slug_overrides: Mapping[str, str],
    salt: bytes,
) -> list[_Write]:
    """Recompute every candidate's ``old`` and ``new`` rows from the snapshots.

    The whole row is checked, not only the changed fields: the reviewed digests
    cover how the row was *built* as well as what it holds, so a claim, an alias
    or the code itself moving underneath the plan is caught here.  A candidate
    that no longer digests to what was reviewed means this is not the plan
    anyone reviewed, and the whole apply is refused before any lock is taken.
    """

    by_table: dict[str, list[Entry]] = defaultdict(list)
    for entry in candidates:
        by_table[entry.table].append(entry)
    writes: list[_Write] = []
    with _snapshots(
        old_source,
        new_source,
        user_claims=user_claims,
        claims=claims,
        family_slug_overrides=family_slug_overrides,
        cohort_slug_overrides=cohort_slug_overrides,
    ) as (old, new, resolution):
        for plan in TABLE_PLANS:
            group = by_table.get(plan.table)
            if not group:
                continue
            new_rows = _fetch(new, plan.table, [entry.source_id for entry in group])
            old_rows = _fetch(old, plan.table, [entry.source_id for entry in group])
            for entry in group:
                if entry.source_id not in old_rows:
                    _refuse("plan-stale")
                try:
                    old_values, _old_identity = _built(plan, old_rows[entry.source_id], resolution)
                    new_values, _new_identity = _built(plan, new_rows[entry.source_id], resolution)
                except _Unresolved:
                    _refuse("plan-stale")
                if (
                    _digest(salt, old_values) != entry.old_digest
                    or _digest(salt, new_values) != entry.new_digest
                ):
                    _refuse("plan-stale")
                # Each field's claimed values are bound to the snapshot too,
                # not only the row's: the compare-and-set trusts ``was``.
                for name, (_outcome, was, now, _target) in entry.fields.items():
                    if (
                        _digest(salt, old_values[name]) != was
                        or _digest(salt, new_values[name]) != now
                    ):
                        _refuse("plan-stale")
                writes.append(
                    _Write(
                        model=plan.model,
                        entry=entry,
                        values={name: new_values[name] for name in entry.fields},
                    )
                )
    return writes


def apply_reconciliation(
    old_source: Path,
    new_source: Path,
    manifest_path: Path,
    *,
    user_claims: Mapping[int, int],
    family_slug_overrides: Mapping[str, str] = MappingProxyType({}),
    cohort_slug_overrides: Mapping[str, str] = MappingProxyType({}),
) -> ApplyReport:
    """Apply the reviewed ``safe_update`` rows of a manifest.  Nothing else.

    Refused, with nothing written, when either snapshot, the target database,
    the importer binding or any claim the manifest relies on is not what it was
    at planning time.  Then inside one transaction, per row: lock the target,
    prove each field still digests to the reviewed target value, and update.  A
    row that moved after planning is skipped and counted, never merged.
    """

    _assert_forbidden_tables_untouched(
        READ_TABLES, FORBIDDEN_TABLES, error_cls=CmpHistoryImportError
    )
    manifest = _read_manifest(manifest_path)
    _check_snapshot(old_source, manifest.baseline_sha256, "baseline-changed-since-plan")
    _check_snapshot(new_source, manifest.source_sha256, "source-changed-since-plan")
    binding_sha256, target_uuid = _binding()
    if binding_sha256 != manifest.binding_sha256:
        _refuse("binding-changed-since-plan")
    if target_uuid != manifest.target_uuid:
        _refuse("target-database-differs")
    candidates = [entry for entry in manifest.entries if entry.kind == "safe_update"]
    claims = CmpHistoryClaims.load()
    for entry in candidates:
        if claims.table(entry.table).get(entry.source_id) != entry.target_id:
            _refuse("claims-changed-since-plan")
    writes = _rebuild(
        old_source,
        new_source,
        candidates,
        user_claims=user_claims,
        claims=claims,
        family_slug_overrides=family_slug_overrides,
        cohort_slug_overrides=cohort_slug_overrides,
        salt=manifest.salt,
    )

    reports: dict[str, TableApply] = {}
    for entry in manifest.entries:
        report = reports.setdefault(entry.table, TableApply(table=entry.table))
        if entry.kind == "safe_update":
            report.candidates += 1
        else:
            report.skipped[entry.kind] += 1
    with _suppress_outbound_notifications(), transaction.atomic():
        for write in writes:
            report = reports[write.entry.table]
            names = tuple(write.values)
            # A row lock, so the proof below and the update are one step: a
            # concurrent writer either commits first and fails the proof, or
            # waits for this transaction.  No-op on SQLite, which serializes
            # writers itself.
            manager = _manager(write.model)
            row = (
                manager.select_for_update()
                .filter(pk=write.entry.target_id)
                .values("pk", *names)
                .first()
            )
            if row is None:
                report.target_missing += 1
                continue
            live = {name: _digest(manifest.salt, row[name]) for name in names}
            if all(live[name] == write.entry.fields[name][3] for name in names):
                manager.filter(pk=write.entry.target_id).update(**write.values)
                report.applied_rows += 1
                report.applied_fields += len(names)
            elif all(live[name] == write.entry.fields[name][2] for name in names):
                report.already_applied += 1
            else:
                report.drifted += 1
    return ApplyReport(tables=list(reports.values()))
