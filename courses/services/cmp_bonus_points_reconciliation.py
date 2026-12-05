"""Reconcile historical CMP enrollment bonus_points after learner-history import.

The learner-history importer is intentionally resumable: completed tables and
already-claimed source rows are skipped.  That makes changing attachment logic
safe for future imports, but it means the change cannot repair enrollment rows
claimed by an earlier run.  This service is the bounded repair path.

It accepts only the exact CMP export recorded by the learner-history binding,
uses only existing enrollment claims, and copies non-zero
``courses_enrollment.bonus_points`` onto target ``Enrollment.bonus_points`` rows,
then recomputes the leaderboard for every affected cohort so both native
activity and historical bonus points are preserved.  Reports contain counts
only; learner identifiers never leave the service.
"""

from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import NoReturn

from django.db import transaction

from accounts.services.cmp_learner_import import _source_digest
from courses.leaderboard import update_leaderboard
from courses.models import Cohort, Enrollment
from courses.models.cmp_import import CmpHistoryClaim, CmpHistoryImportBinding
from courses.services.cmp_learner_history_import import BINDING_KIND


class CmpBonusPointsReconciliationError(RuntimeError):
    """A bounded refusal code safe to include in an operations log."""


@dataclass(frozen=True, slots=True)
class CmpBonusPointsReconciliationResult:
    source_bonus_enrollments: int
    claims_matched: int
    unclaimed_source_enrollments: int
    targets_matched: int
    already_current: int
    updates_required: int
    updated: int
    courses_recomputed: int
    applied: bool

    def summary(self) -> dict[str, int | bool]:
        return asdict(self)


def _refuse(code: str) -> NoReturn:
    raise CmpBonusPointsReconciliationError(code)


def _refuse_source_sidecars(path: Path) -> None:
    """Require one standalone SQLite file, not a live WAL-backed database."""

    sidecars = (
        Path(f"{path}-wal"),
        Path(f"{path}-shm"),
        Path(f"{path}-journal"),
    )
    if any(sidecar.exists() for sidecar in sidecars):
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


def _source_bonus_points(
    path: Path,
    *,
    source_course_slug: str | None = None,
) -> dict[int, int]:
    _refuse_source_sidecars(path)
    try:
        connection = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
    except sqlite3.Error:
        _refuse("source-unreadable")
    try:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()
        if integrity != ("ok",):
            _refuse("source-integrity-invalid")
        if source_course_slug is not None:
            courses = connection.execute(
                "SELECT id FROM courses_course WHERE slug = ?",
                (source_course_slug,),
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
        else:
            rows = connection.execute(
                "SELECT id, bonus_points FROM courses_enrollment "
                "WHERE bonus_points IS NOT NULL AND bonus_points != 0"
            ).fetchall()
    except sqlite3.Error:
        _refuse("source-schema-invalid")
    finally:
        connection.close()

    bonuses: dict[int, int] = {}
    for source_id, raw_bonus in rows:
        try:
            bonus_points = int(raw_bonus)
        except (TypeError, ValueError):
            _refuse("source-bonus-points-invalid")
        if bonus_points < 0:
            _refuse("source-bonus-points-invalid")
        if bonus_points == 0:
            continue
        bonuses[int(source_id)] = bonus_points
    return bonuses


def _claimed_targets(
    source_bonuses: dict[int, int],
    *,
    for_update: bool = False,
) -> dict[int, int]:
    if not source_bonuses:
        return {}
    queryset = CmpHistoryClaim.objects.filter(
        table="courses_enrollment",
        source_id__in=source_bonuses,
    )
    if for_update:
        queryset = queryset.select_for_update()
    return dict(queryset.values_list("source_id", "target_id"))


def _bonuses_by_target(
    source_bonuses: dict[int, int],
    claims: dict[int, int],
) -> dict[int, int]:
    bonuses: dict[int, int] = {}
    for source_id, target_id in claims.items():
        source_bonus = source_bonuses[source_id]
        existing = bonuses.get(target_id)
        if existing is not None and existing != source_bonus:
            _refuse("conflicting-target-bonus-points")
        bonuses[target_id] = source_bonus
    return bonuses


def _target_cohort(slug: str) -> Cohort:
    try:
        return Cohort.objects.get(slug=slug)
    except Cohort.DoesNotExist:
        _refuse("target-cohort-missing")
    except Cohort.MultipleObjectsReturned:
        _refuse("target-cohort-ambiguous")


def _reconcile_targets(
    *,
    cohort: Cohort | None,
    bonuses_by_target: dict[int, int],
    apply: bool,
) -> tuple[int, int, int, int]:
    if not bonuses_by_target:
        return 0, 0, 0, 0

    queryset = Enrollment.objects.filter(pk__in=bonuses_by_target).select_related("course")
    if apply:
        queryset = queryset.select_for_update()
    targets = {enrollment.pk: enrollment for enrollment in queryset}
    if len(targets) != len(bonuses_by_target):
        _refuse("enrollment-target-gap")
    if cohort is not None and any(
        enrollment.course_id != cohort.pk for enrollment in targets.values()
    ):
        _refuse("target-cohort-mismatch")

    changed: list[Enrollment] = []
    affected_courses: dict[int, Cohort] = {}
    for target_id, source_bonus in bonuses_by_target.items():
        enrollment = targets[target_id]
        if enrollment.bonus_points != source_bonus:
            enrollment.bonus_points = source_bonus
            changed.append(enrollment)
            affected_courses[enrollment.course_id] = enrollment.course

    already_current = len(targets) - len(changed)
    courses_recomputed = len(affected_courses)
    if apply and changed:
        Enrollment.objects.bulk_update(changed, ("bonus_points",))
        for affected_course in affected_courses.values():
            update_leaderboard(affected_course)
    return len(targets), already_current, len(changed), courses_recomputed


def _locked_apply(
    *,
    expected_binding_id: int,
    expected_digest: str,
    expected_claims: dict[int, int],
    expected_cohort_id: int | None,
    target_cohort_slug: str | None,
    source_bonuses: dict[int, int],
) -> tuple[int, int, int, int]:
    try:
        binding = CmpHistoryImportBinding.objects.select_for_update().get(kind=BINDING_KIND)
    except CmpHistoryImportBinding.DoesNotExist:
        _refuse("learner-history-binding-drift")
    if binding.pk != expected_binding_id or binding.source_sha256 != expected_digest:
        _refuse("learner-history-binding-drift")

    cohort: Cohort | None = None
    if target_cohort_slug is not None:
        try:
            cohort = Cohort.objects.select_for_update().get(slug=target_cohort_slug)
        except Cohort.DoesNotExist:
            _refuse("target-cohort-drift")
        except Cohort.MultipleObjectsReturned:
            _refuse("target-cohort-drift")
        if cohort.pk != expected_cohort_id:
            _refuse("target-cohort-drift")

    claims = _claimed_targets(source_bonuses, for_update=True)
    if claims != expected_claims:
        _refuse("enrollment-claim-drift")
    bonuses_by_target = _bonuses_by_target(source_bonuses, claims)
    return _reconcile_targets(
        cohort=cohort,
        bonuses_by_target=bonuses_by_target,
        apply=True,
    )


def reconcile_cmp_enrollment_bonus_points(
    source: Path,
    *,
    source_course_slug: str | None = None,
    target_cohort_slug: str | None = None,
    apply: bool = False,
) -> CmpBonusPointsReconciliationResult:
    """Reconcile historical CMP enrollment bonus_points through claims.

    Dry-run is the default.  Applying runs target validation, updates
    ``Enrollment.bonus_points``, and recomputes affected cohort leaderboards
    under one database transaction.  The source is hashed again immediately
    before that transaction so a file changed since initial validation is
    refused.
    """

    try:
        source = source.expanduser().resolve(strict=True)
    except OSError:
        _refuse("source-unavailable")
    if not source.is_file():
        _refuse("source-unavailable")

    expected_binding_id, expected_digest = _bound_source(source)
    source_bonuses = _source_bonus_points(
        source,
        source_course_slug=source_course_slug,
    )
    claims = _claimed_targets(source_bonuses)
    unclaimed = len(source_bonuses) - len(claims)
    bonuses_by_target = _bonuses_by_target(source_bonuses, claims)
    cohort = _target_cohort(target_cohort_slug) if target_cohort_slug is not None else None

    if not apply:
        matched, already_current, updates_required, _courses = _reconcile_targets(
            cohort=cohort,
            bonuses_by_target=bonuses_by_target,
            apply=False,
        )
        return CmpBonusPointsReconciliationResult(
            source_bonus_enrollments=len(source_bonuses),
            claims_matched=len(claims),
            unclaimed_source_enrollments=unclaimed,
            targets_matched=matched,
            already_current=already_current,
            updates_required=updates_required,
            updated=0,
            courses_recomputed=0,
            applied=False,
        )

    _refuse_source_sidecars(source)
    if _source_digest(source, error_cls=CmpBonusPointsReconciliationError) != expected_digest:
        _refuse("source-changed-during-reconciliation")
    with transaction.atomic():
        matched, already_current, updates_required, courses_recomputed = _locked_apply(
            expected_binding_id=expected_binding_id,
            expected_digest=expected_digest,
            expected_claims=claims,
            expected_cohort_id=cohort.pk if cohort is not None else None,
            target_cohort_slug=target_cohort_slug,
            source_bonuses=source_bonuses,
        )
    return CmpBonusPointsReconciliationResult(
        source_bonus_enrollments=len(source_bonuses),
        claims_matched=len(claims),
        unclaimed_source_enrollments=unclaimed,
        targets_matched=matched,
        already_current=already_current,
        updates_required=updates_required,
        updated=updates_required,
        courses_recomputed=courses_recomputed,
        applied=True,
    )
