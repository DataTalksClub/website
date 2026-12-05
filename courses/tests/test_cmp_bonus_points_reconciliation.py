"""The scoped repair that retains accrued CMP referral points.

The fixture reproduces the measured GenMedia shape: enrollments whose native
leaderboard recomputation dropped the CMP bonus (source total 1, site total 0,
bonus 1; and source total 8, site total 7 of newer native work, bonus 8), plus
one whose stored total still carries the bonus CMP counted.
"""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import tempfile
from pathlib import Path

from django.test import TestCase
from django.utils import timezone

from accounts.models import User
from courses.models import Cohort, Course, Enrollment, Homework, Submission
from courses.models.cmp_import import CmpHistoryClaim, CmpHistoryImportBinding
from courses.services.cmp_bonus_points_reconciliation import (
    CmpBonusPointsReconciliationError,
    reconcile_cmp_enrollment_bonus_points,
)
from courses.services.cmp_learner_history_import import BINDING_KIND

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SOURCE_COURSE = "production-ai-agents-generative-media"
TARGET_COHORT = "production-ai-agents-generative-media-2026"


class CmpBonusPointsReconciliationTests(TestCase):
    def setUp(self) -> None:
        scratch = PROJECT_ROOT / ".tmp"
        scratch.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="cmp-bonus-reconcile-", dir=scratch))
        self.addCleanup(shutil.rmtree, self.root, True)

        family = Course.objects.create(slug="genmedia", title="GenMedia")
        self.cohort = Cohort.objects.create(
            course=family, slug=TARGET_COHORT, identifier="2026", year=2026, title="GenMedia"
        )
        self.homework = Homework.objects.create(
            course=self.cohort, slug="hw1", title="HW 1", due_date=timezone.now()
        )
        self.dropped = self.enrollment("dropped", total=0, position=3)
        self.native = self.enrollment("native", total=7, position=1)
        self.carried = self.enrollment("carried", total=1, position=2)
        # Not bonus-bearing; its stored total deliberately disagrees with its
        # coursework so a recomputation would be visible.
        self.bystander = self.enrollment("bystander", total=5, position=4)
        Submission.objects.create(
            homework=self.homework,
            student=self.native.student,
            enrollment=self.native,
            questions_score=7,
            total_score=7,
        )
        self.rows = [(1, 1), (2, 8), (3, 1)]
        self.claims = {1: self.dropped, 2: self.native, 3: self.carried}

    def enrollment(self, name: str, *, total: int, position: int) -> Enrollment:
        return Enrollment.objects.create(
            student=User.objects.create_user(username=name),
            course=self.cohort,
            total_score=total,
            position_on_leaderboard=position,
        )

    def source(self, *, bind: bool = True) -> Path:
        path = self.root / "source.sqlite3"
        connection = sqlite3.connect(path)
        try:
            connection.executescript(
                """
                CREATE TABLE courses_course (id INTEGER PRIMARY KEY, slug TEXT NOT NULL);
                CREATE TABLE courses_enrollment (
                    id INTEGER PRIMARY KEY, course_id INTEGER NOT NULL, bonus_points INTEGER
                );
                """
            )
            connection.executemany(
                "INSERT INTO courses_course (id, slug) VALUES (?, ?)",
                [(40, SOURCE_COURSE), (41, "other-course")],
            )
            connection.executemany(
                "INSERT INTO courses_enrollment (id, course_id, bonus_points) VALUES (?, 40, ?)",
                self.rows,
            )
            # Another course's bonus and zero bonuses are out of scope.
            connection.execute("INSERT INTO courses_enrollment VALUES (90, 41, 5)")
            connection.execute("INSERT INTO courses_enrollment VALUES (91, 40, 0)")
            connection.commit()
        finally:
            connection.close()
        if bind:
            CmpHistoryImportBinding.objects.create(
                kind=BINDING_KIND,
                schema_version=2,
                importer_version="fixture",
                source_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            )
        for source_id, enrollment in self.claims.items():
            CmpHistoryClaim.objects.create(
                table="courses_enrollment", source_id=source_id, target_id=enrollment.pk
            )
        return path

    def reconcile(self, source: Path, *, apply: bool = False):
        return reconcile_cmp_enrollment_bonus_points(
            source,
            source_course_slug=SOURCE_COURSE,
            target_cohort_slug=TARGET_COHORT,
            apply=apply,
        )

    def scores(self) -> dict[str, tuple[int, int, int | None]]:
        return {
            enrollment.student.username: (
                enrollment.total_score,
                enrollment.bonus_points,
                enrollment.position_on_leaderboard,
            )
            for enrollment in Enrollment.objects.select_related("student")
        }

    def test_dry_run_reports_the_work_and_writes_nothing(self) -> None:
        source = self.source()
        before = self.scores()

        result = self.reconcile(source)

        self.assertEqual(self.scores(), before)
        self.assertEqual(
            result.summary(),
            {
                "source_bonus_enrollments": 3,
                "source_bonus_points": 10,
                "already_current": 0,
                "updates_required": 3,
                "total_score_increases": 2,
                "updated": 0,
                "applied": False,
            },
        )

    def test_apply_keeps_native_work_adds_the_bonus_and_reranks_only_by_stored_totals(
        self,
    ) -> None:
        source = self.source()

        result = self.reconcile(source, apply=True)

        self.assertEqual(result.updated, 3)
        self.assertEqual(
            self.scores(),
            {
                "native": (15, 8, 1),  # 7 newer native points + 8 accrued
                "bystander": (5, 0, 2),  # total untouched, only re-ranked
                "dropped": (1, 1, 3),
                "carried": (1, 1, 4),  # already counted the bonus: total unchanged
            },
        )

    def test_replay_changes_nothing(self) -> None:
        source = self.source()
        self.reconcile(source, apply=True)
        after = self.scores()

        replay = self.reconcile(source, apply=True)

        self.assertEqual(self.scores(), after)
        self.assertEqual((replay.updates_required, replay.already_current), (0, 3))

    def test_a_finished_cohort_is_refused_and_not_reranked(self) -> None:
        Cohort.objects.filter(pk=self.cohort.pk).update(finished=True)
        source = self.source()
        before = self.scores()

        for apply in (False, True):
            with self.assertRaisesMessage(
                CmpBonusPointsReconciliationError, "target-cohort-finished"
            ):
                self.reconcile(source, apply=apply)
        self.assertEqual(self.scores(), before)

    def test_a_total_that_would_go_down_is_refused_not_overwritten(self) -> None:
        Enrollment.objects.filter(pk=self.carried.pk).update(total_score=20)
        source = self.source()
        before = self.scores()

        with self.assertRaisesMessage(
            CmpBonusPointsReconciliationError, "total-score-would-decrease"
        ):
            self.reconcile(source, apply=True)
        self.assertEqual(self.scores(), before)

    def test_an_unclaimed_bonus_enrollment_is_refused(self) -> None:
        del self.claims[3]
        source = self.source()

        with self.assertRaisesMessage(CmpBonusPointsReconciliationError, "enrollment-claim-gap"):
            self.reconcile(source)

    def test_a_target_in_another_cohort_is_refused(self) -> None:
        other = Cohort.objects.create(
            course=self.cohort.course, slug="genmedia-2025", identifier="2025", year=2025
        )
        Enrollment.objects.filter(pk=self.carried.pk).update(course=other)
        source = self.source()

        with self.assertRaisesMessage(CmpBonusPointsReconciliationError, "target-cohort-mismatch"):
            self.reconcile(source, apply=True)

    def test_an_export_other_than_the_bound_one_is_refused(self) -> None:
        source = self.source(bind=False)
        CmpHistoryImportBinding.objects.create(
            kind=BINDING_KIND, schema_version=2, importer_version="fixture", source_sha256="0" * 64
        )

        with self.assertRaisesMessage(CmpBonusPointsReconciliationError, "source-digest-mismatch"):
            self.reconcile(source)
