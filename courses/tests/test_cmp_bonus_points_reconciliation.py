from __future__ import annotations

import hashlib
import shutil
import sqlite3
import tempfile
from pathlib import Path
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from accounts.models import User
from courses.leaderboard import update_leaderboard
from courses.models import Cohort, Course, Enrollment, Homework, Submission
from courses.models.cmp_import import CmpHistoryClaim, CmpHistoryImportBinding
from courses.services import cmp_bonus_points_reconciliation as service
from courses.services.cmp_bonus_points_reconciliation import (
    CmpBonusPointsReconciliationError,
    reconcile_cmp_enrollment_bonus_points,
)
from courses.services.cmp_learner_history_import import BINDING_KIND

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class CmpBonusPointsReconciliationTests(TestCase):
    def setUp(self) -> None:
        scratch = PROJECT_ROOT / ".tmp"
        scratch.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="cmp-bonus-reconcile-", dir=scratch))
        self.addCleanup(shutil.rmtree, self.root, True)

        genmedia_family = Course.objects.create(
            slug="production-ai-agents-generative-media",
            title="Generative Media",
        )
        self.genmedia = Cohort.objects.create(
            course=genmedia_family,
            slug="production-ai-agents-generative-media-2026",
            identifier="2026",
            year=2026,
            title="Generative Media 2026",
        )
        frozen_family = Course.objects.create(
            slug="ml-zoomcamp",
            title="ML Zoomcamp",
        )
        self.frozen = Cohort.objects.create(
            course=frozen_family,
            slug="ml-zoomcamp-2025",
            identifier="2025",
            year=2025,
            title="ML Zoomcamp 2025",
        )

        self.hw = Homework.objects.create(
            course=self.genmedia,
            slug="module1",
            title="Homework 1",
            due_date=timezone.now(),
        )

        self.enrollments: list[Enrollment] = []
        for idx in range(5):
            user = User.objects.create_user(username=f"learner-{idx}")
            cohort = self.genmedia if idx < 4 else self.frozen
            enrollment = Enrollment.objects.create(
                student=user,
                course=cohort,
                total_score=0,
            )
            self.enrollments.append(enrollment)

        # Native activity on the 4th genmedia learner (7 points from homework)
        Submission.objects.create(
            homework=self.hw,
            student=self.enrollments[3].student,
            enrollment=self.enrollments[3],
            questions_score=7,
            total_score=7,
        )
        update_leaderboard(self.genmedia)
        self.enrollments[3].refresh_from_db()
        self.assertEqual(self.enrollments[3].total_score, 7)

        # Frozen cohort already has total_score copied from CMP (e.g. 10 = 9 + 1 bonus)
        self.enrollments[4].total_score = 10
        self.enrollments[4].save(update_fields=["total_score"])

    def source(
        self,
        rows: list[tuple[int, int, int | None]],
        *,
        courses: list[tuple[int, str]] | None = None,
    ) -> Path:
        path = self.root / "source.sqlite3"
        connection = sqlite3.connect(path)
        try:
            connection.executescript(
                """
                CREATE TABLE courses_course (id INTEGER PRIMARY KEY, slug TEXT NOT NULL);
                CREATE TABLE courses_enrollment (
                    id INTEGER PRIMARY KEY,
                    course_id INTEGER NOT NULL,
                    bonus_points INTEGER
                );
                """
            )
            course_rows = courses or [
                (1, "production-ai-agents-generative-media"),
                (2, "ml-zoomcamp-2025"),
            ]
            connection.executemany(
                "INSERT INTO courses_course (id, slug) VALUES (?, ?)",
                course_rows,
            )
            connection.executemany(
                "INSERT INTO courses_enrollment (id, course_id, bonus_points) VALUES (?, ?, ?)",
                rows,
            )
            connection.commit()
        finally:
            connection.close()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        CmpHistoryImportBinding.objects.create(
            kind=BINDING_KIND,
            schema_version=2,
            importer_version="fixture",
            source_sha256=digest,
        )
        return path

    def claim(self, source_id: int, enrollment: Enrollment) -> None:
        CmpHistoryClaim.objects.create(
            table="courses_enrollment",
            source_id=source_id,
            target_id=enrollment.pk,
        )

    def test_dry_run_is_read_only_and_reports_counts(self) -> None:
        source = self.source([(101, 1, 1), (102, 1, 1), (103, 1, 1), (104, 1, 8)])
        for idx in range(4):
            self.claim(101 + idx, self.enrollments[idx])

        result = reconcile_cmp_enrollment_bonus_points(source)

        for idx in range(4):
            self.enrollments[idx].refresh_from_db()
            self.assertEqual(self.enrollments[idx].bonus_points, 0)
        self.assertEqual(self.enrollments[3].total_score, 7)
        self.assertEqual(
            result.summary(),
            {
                "source_bonus_enrollments": 4,
                "claims_matched": 4,
                "unclaimed_source_enrollments": 0,
                "targets_matched": 4,
                "already_current": 0,
                "updates_required": 4,
                "updated": 0,
                "courses_recomputed": 0,
                "applied": False,
            },
        )

    def test_apply_preserves_native_activity_and_historical_bonuses_and_is_idempotent(self) -> None:
        # Mirrors prod genmedia: (1, 0, 1) x3 and (8, 7, 8) x1, plus frozen cohort bonus=1,
        # plus an unclaimed enrollment in a deferred cohort (source_id=999).
        source = self.source(
            [
                (101, 1, 1),
                (102, 1, 1),
                (103, 1, 1),
                (104, 1, 8),
                (105, 2, 1),
                (106, 1, 0),
                (999, 2, 3),
            ]
        )
        for idx in range(5):
            self.claim(101 + idx, self.enrollments[idx])

        # Also give frozen enrollment a homework submission so update_leaderboard keeps 9+1=10
        frozen_hw = Homework.objects.create(
            course=self.frozen,
            slug="hw1",
            title="HW 1",
            due_date=timezone.now(),
        )
        Submission.objects.create(
            homework=frozen_hw,
            student=self.enrollments[4].student,
            enrollment=self.enrollments[4],
            questions_score=9,
            total_score=9,
        )

        first = reconcile_cmp_enrollment_bonus_points(source, apply=True)
        self.assertEqual(
            first.summary(),
            {
                "source_bonus_enrollments": 6,
                "claims_matched": 5,
                "unclaimed_source_enrollments": 1,
                "targets_matched": 5,
                "already_current": 0,
                "updates_required": 5,
                "updated": 5,
                "courses_recomputed": 2,
                "applied": True,
            },
        )

        for e in self.enrollments:
            e.refresh_from_db()
        self.assertEqual(self.enrollments[0].bonus_points, 1)
        self.assertEqual(self.enrollments[0].total_score, 1)
        self.assertEqual(self.enrollments[1].bonus_points, 1)
        self.assertEqual(self.enrollments[1].total_score, 1)
        self.assertEqual(self.enrollments[2].bonus_points, 1)
        self.assertEqual(self.enrollments[2].total_score, 1)
        # Native activity (7) + historical bonus (8) = 15
        self.assertEqual(self.enrollments[3].bonus_points, 8)
        self.assertEqual(self.enrollments[3].total_score, 15)
        # Frozen cohort (9) + historical bonus (1) = 10
        self.assertEqual(self.enrollments[4].bonus_points, 1)
        self.assertEqual(self.enrollments[4].total_score, 10)

        # Subsequent native leaderboard recomputation still preserves all bonuses
        update_leaderboard(self.genmedia)
        self.enrollments[0].refresh_from_db()
        self.enrollments[3].refresh_from_db()
        self.assertEqual(self.enrollments[0].total_score, 1)
        self.assertEqual(self.enrollments[3].total_score, 15)

        # Replay is a strict no-op
        second = reconcile_cmp_enrollment_bonus_points(source, apply=True)
        self.assertEqual(
            second.summary(),
            {
                "source_bonus_enrollments": 6,
                "claims_matched": 5,
                "unclaimed_source_enrollments": 1,
                "targets_matched": 5,
                "already_current": 5,
                "updates_required": 0,
                "updated": 0,
                "courses_recomputed": 0,
                "applied": True,
            },
        )

    def test_refuses_missing_binding_or_digest_mismatch(self) -> None:
        source = self.source([(101, 1, 1)])
        CmpHistoryImportBinding.objects.update(source_sha256="0" * 64)
        with self.assertRaisesMessage(CmpBonusPointsReconciliationError, "source-digest-mismatch"):
            reconcile_cmp_enrollment_bonus_points(source)

        CmpHistoryImportBinding.objects.all().delete()
        with self.assertRaisesMessage(
            CmpBonusPointsReconciliationError, "learner-history-binding-missing"
        ):
            reconcile_cmp_enrollment_bonus_points(source)

    def test_refuses_sidecars_and_negative_bonus(self) -> None:
        source = self.source([(101, 1, 1)])
        wal = Path(f"{source}-wal")
        wal.write_bytes(b"wal")
        with self.assertRaisesMessage(CmpBonusPointsReconciliationError, "source-not-standalone"):
            reconcile_cmp_enrollment_bonus_points(source)
        wal.unlink()

        bad_source = self.root / "bad.sqlite3"
        shutil.copy2(source, bad_source)
        conn = sqlite3.connect(bad_source)
        try:
            conn.execute("UPDATE courses_enrollment SET bonus_points = -2 WHERE id = 101")
            conn.commit()
        finally:
            conn.close()
        CmpHistoryImportBinding.objects.update(
            source_sha256=hashlib.sha256(bad_source.read_bytes()).hexdigest()
        )
        with self.assertRaisesMessage(
            CmpBonusPointsReconciliationError, "source-bonus-points-invalid"
        ):
            reconcile_cmp_enrollment_bonus_points(bad_source)

    def test_refuses_conflicting_target_bonuses(self) -> None:
        source = self.source([(101, 1, 1), (102, 1, 2)])
        self.claim(101, self.enrollments[0])
        self.claim(102, self.enrollments[0])
        with self.assertRaisesMessage(
            CmpBonusPointsReconciliationError, "conflicting-target-bonus-points"
        ):
            reconcile_cmp_enrollment_bonus_points(source)

    def test_refuses_source_changed_before_apply(self) -> None:
        source = self.source([(101, 1, 1)])
        self.claim(101, self.enrollments[0])
        original_digest = service._source_digest
        calls = 0

        def mutate_then_digest(path: Path, *, error_cls):
            nonlocal calls
            calls += 1
            if calls == 2:
                return "f" * 64
            return original_digest(path, error_cls=error_cls)

        with mock.patch.object(service, "_source_digest", side_effect=mutate_then_digest):
            with self.assertRaisesMessage(
                CmpBonusPointsReconciliationError,
                "source-changed-during-reconciliation",
            ):
                reconcile_cmp_enrollment_bonus_points(source, apply=True)
