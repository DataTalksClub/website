"""Carry accrued CMP referral points onto one already-imported, unfinished cohort.

CMP stored each learner's accrued referral score as ``courses_enrollment.
bonus_points`` and counted it inside ``total_score``.  The learner-history
import copied ``total_score`` but had nowhere to keep the bonus, so a native
leaderboard recomputation on the site drops it.  The importer now keeps it in
``Enrollment.bonus_points`` and the leaderboard adds it back; this service is
the bounded repair for enrollments an earlier run already claimed.

Scope is deliberately narrow:

* the exact CMP export recorded by the learner-history binding, and only
  enrollments that binding already claimed;
* one named source course and one named site cohort, and never a finished
  cohort -- a closed leaderboard is history and is not re-ranked;
* each changed enrollment's total becomes its *current* site coursework plus
  the bonus, so native work newer than the export is kept.  A total that would
  go down (score the site holds that its coursework does not explain) is
  refused rather than overwritten;
* only that cohort's positions are re-ranked, from stored totals; no other
  enrollment's total is recomputed.

This retains points already accrued.  It is not the referral ledger
(``courses_referralreward``) and it awards nothing new.  Reports contain
counts only.
"""

from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import NoReturn

from django.db import transaction

from accounts.services.cmp_learner_import import _source_digest
from courses.leaderboard import coursework_scores, rerank_leaderboard
from courses.models import Cohort, Enrollment
from courses.models.cmp_import import CmpHistoryClaim, CmpHistoryImportBinding
from courses.services.cmp_learner_history_import import BINDING_KIND


class CmpBonusPointsReconciliationError(RuntimeError):
    """A bounded refusal code safe to include in an operations log."""


@dataclass(frozen=True, slots=True)
class CmpBonusPointsReconciliationResult:
    source_bonus_enrollments: int
    source_bonus_points: int
    already_current: int
    updates_required: int
    total_score_increases: int
    updated: int
    applied: bool

    def summary(self) -> dict[str, int | bool]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class _Plan:
    changed: list[Enrollment]
    already_current: int
    total_score_increases: int


def _refuse(code: str) -> NoReturn:
    raise CmpBonusPointsReconciliationError(code)


def _refuse_source_sidecars(path: Path) -> None:
    """Require one standalone SQLite file whose hashed bytes are the bytes read."""

    for suffix in ("-wal", "-shm", "-journal"):
        if Path(f"{path}{suffix}").exists():
            _refuse("source-not-standalone")


def _bound_source(path: Path) -> tuple[int, str]:
    _refuse_source_sidecars(path)
    digest = _source_digest(path, error_cls=CmpBonusPointsReconciliationError)
    try:
        binding = CmpHistoryImportBinding.objects.get(kind=BINDING_KIND)
    except CmpHistoryImportBinding.DoesNotExist:
        _refuse("learner-history-binding-missing")
    if binding.source_sha256 != digest:
        _refuse("source-digest-mismatch")
    return binding.pk, digest


def _source_bonus_points(path: Path, source_course_slug: str) -> dict[int, int]:
    _refuse_source_sidecars(path)
    try:
        connection = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
    except sqlite3.Error:
        _refuse("source-unreadable")
    try:
        if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            _refuse("source-integrity-invalid")
        courses = connection.execute(
            "SELECT id FROM courses_course WHERE slug = ?", (source_course_slug,)
        ).fetchall()
        if not courses:
            _refuse("source-course-missing")
        if len(courses) != 1:
            _refuse("source-course-ambiguous")
        rows = connection.execute(
            "SELECT id, bonus_points FROM courses_enrollment "
            "WHERE course_id = ? AND bonus_points IS NOT NULL AND bonus_points != 0",
            (courses[0][0],),
        ).fetchall()
    except sqlite3.Error:
        _refuse("source-schema-invalid")
    finally:
        connection.close()

    bonuses: dict[int, int] = {}
    for source_id, raw_bonus in rows:
        if not isinstance(raw_bonus, int) or raw_bonus < 0:
            _refuse("source-bonus-points-invalid")
        bonuses[int(source_id)] = raw_bonus
    return bonuses


def _bonuses_by_target(source_bonuses: dict[int, int], *, for_update: bool) -> dict[int, int]:
    queryset = CmpHistoryClaim.objects.filter(
        table="courses_enrollment",
        source_id__in=source_bonuses,
    )
    if for_update:
        queryset = queryset.select_for_update()
    claims = dict(queryset.values_list("source_id", "target_id"))
    if len(claims) != len(source_bonuses):
        _refuse("enrollment-claim-gap")
    bonuses: dict[int, int] = {}
    for source_id, target_id in claims.items():
        if bonuses.setdefault(target_id, source_bonuses[source_id]) != source_bonuses[source_id]:
            _refuse("conflicting-target-bonus-points")
    return bonuses


def _target_cohort(slug: str, *, for_update: bool) -> Cohort:
    queryset = Cohort.objects.select_for_update() if for_update else Cohort.objects
    try:
        cohort = queryset.get(slug=slug)
    except Cohort.DoesNotExist:
        _refuse("target-cohort-missing")
    except Cohort.MultipleObjectsReturned:
        _refuse("target-cohort-ambiguous")
    if cohort.finished:
        _refuse("target-cohort-finished")
    return cohort


def _plan(cohort: Cohort, bonuses_by_target: dict[int, int], *, for_update: bool) -> _Plan:
    queryset = Enrollment.objects.filter(pk__in=bonuses_by_target)
    if for_update:
        queryset = queryset.select_for_update()
    targets = list(queryset)
    if len(targets) != len(bonuses_by_target):
        _refuse("enrollment-target-gap")
    if any(enrollment.course_id != cohort.pk for enrollment in targets):
        _refuse("target-cohort-mismatch")

    coursework = coursework_scores(cohort)
    changed: list[Enrollment] = []
    increases = 0
    for enrollment in targets:
        bonus = bonuses_by_target[enrollment.pk]
        total = coursework.get(enrollment.pk, 0) + bonus
        if enrollment.bonus_points == bonus and enrollment.total_score == total:
            continue
        if total < enrollment.total_score:
            _refuse("total-score-would-decrease")
        if total > enrollment.total_score:
            increases += 1
        enrollment.bonus_points = bonus
        enrollment.total_score = total
        changed.append(enrollment)
    return _Plan(
        changed=changed,
        already_current=len(targets) - len(changed),
        total_score_increases=increases,
    )


def reconcile_cmp_enrollment_bonus_points(
    source: Path,
    *,
    source_course_slug: str,
    target_cohort_slug: str,
    apply: bool = False,
) -> CmpBonusPointsReconciliationResult:
    """Retain one cohort's accrued CMP referral points.  Dry-run by default.

    Applying re-validates the binding, cohort and claims under row locks, writes
    ``bonus_points`` and ``total_score`` for changed enrollments only, and
    re-ranks that one cohort, all in one transaction.  The source is hashed
    again first, so a file changed since validation is refused.
    """

    try:
        source = source.expanduser().resolve(strict=True)
    except OSError:
        _refuse("source-unavailable")
    if not source.is_file():
        _refuse("source-unavailable")

    binding_id, digest = _bound_source(source)
    source_bonuses = _source_bonus_points(source, source_course_slug)
    bonuses_by_target = _bonuses_by_target(source_bonuses, for_update=False)
    cohort = _target_cohort(target_cohort_slug, for_update=False)

    if apply:
        _refuse_source_sidecars(source)
        if _source_digest(source, error_cls=CmpBonusPointsReconciliationError) != digest:
            _refuse("source-changed-during-reconciliation")
        with transaction.atomic():
            binding = (
                CmpHistoryImportBinding.objects.select_for_update()
                .filter(kind=BINDING_KIND)
                .first()
            )
            if binding is None or binding.pk != binding_id or binding.source_sha256 != digest:
                _refuse("learner-history-binding-drift")
            if _target_cohort(target_cohort_slug, for_update=True).pk != cohort.pk:
                _refuse("target-cohort-drift")
            if _bonuses_by_target(source_bonuses, for_update=True) != bonuses_by_target:
                _refuse("enrollment-claim-drift")
            plan = _plan(cohort, bonuses_by_target, for_update=True)
            if plan.changed:
                Enrollment.objects.bulk_update(plan.changed, ("bonus_points", "total_score"))
                rerank_leaderboard(cohort)
    else:
        plan = _plan(cohort, bonuses_by_target, for_update=False)

    return CmpBonusPointsReconciliationResult(
        source_bonus_enrollments=len(source_bonuses),
        source_bonus_points=sum(source_bonuses.values()),
        already_current=plan.already_current,
        updates_required=len(plan.changed),
        total_score_increases=plan.total_score_increases,
        updated=len(plan.changed) if apply else 0,
        applied=apply,
    )
