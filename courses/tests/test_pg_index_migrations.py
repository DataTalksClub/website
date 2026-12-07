"""Tests for concurrent performance index migrations and course/leaderboard query budgets."""

from __future__ import annotations

import importlib
from types import SimpleNamespace
from unittest.mock import MagicMock

from django.contrib.auth import get_user_model
from django.db import NotSupportedError, connection, migrations, models
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext

from core.migration_operations import AddIndexConcurrently
from courses.models import Cohort, Course, Enrollment


class AddIndexConcurrentlyOperationTests(SimpleTestCase):
    def test_uses_concurrently_on_postgresql_and_rejects_atomic_block(self) -> None:
        index = models.Index(fields=["course"], name="test_concurrent_idx")
        op = AddIndexConcurrently(model_name="enrollment", index=index)
        self.assertFalse(op.atomic)

        state = MagicMock()
        state.apps.get_model.return_value = Enrollment

        fake_conn = SimpleNamespace(vendor="postgresql", alias="default", in_atomic_block=True)
        schema_editor = MagicMock(connection=fake_conn)
        with self.assertRaises(NotSupportedError):
            op.database_forwards("courses", schema_editor, state, state)

        fake_conn.in_atomic_block = False
        op.database_forwards("courses", schema_editor, state, state)
        schema_editor.add_index.assert_called_once_with(Enrollment, index, concurrently=True)

        op.database_backwards("courses", schema_editor, state, state)
        schema_editor.remove_index.assert_called_once_with(Enrollment, index, concurrently=True)

    def test_all_new_index_migrations_are_non_atomic_and_concurrent(self) -> None:
        migration_modules = (
            "courses.migrations.0054_concurrent_perf_indexes",
            "event_registrants.migrations.0012_eventregistrantidentity_norm_email_idx",
            "content.migrations.0010_synceddocument_source_updated_idx",
        )
        for mod_path in migration_modules:
            with self.subTest(migration=mod_path):
                mod = importlib.import_module(mod_path)
                migration_cls = mod.Migration
                self.assertFalse(migration_cls.atomic)
                self.assertTrue(migration_cls.operations)
                for op in migration_cls.operations:
                    self.assertIsInstance(op, (AddIndexConcurrently, migrations.RenameIndex))


class PerformanceIndexesPresentTests(TestCase):
    def test_all_five_performance_indexes_exist_in_schema(self) -> None:
        expected = {
            "courses_courseregistration": "courses_reg_camp_course_dt_idx",
            "courses_enrollment": "courses_enr_cert_course_idx",
            "event_registrants_eventregistrantidentity": "event_reg_ident_norm_email_idx",
            "event_registrants_eventregistration": "evt_reg_attending_evt_id_idx",
            "content_synceddocument": "synced_doc_source_updated_idx",
        }
        with connection.cursor() as cursor:
            for table, index_name in expected.items():
                with self.subTest(table=table, index=index_name):
                    constraints = connection.introspection.get_constraints(cursor, table)
                    self.assertIn(index_name, constraints)
                    self.assertTrue(constraints[index_name]["index"])


class CourseAndLeaderboardQueryBudgetTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        user_model = get_user_model()
        cls.course = Course.objects.create(
            slug="budget-zoomcamp",
            title="Budget Zoomcamp",
            description="Course fixture for query budget checks.",
            visible=True,
        )
        cls.cohort = Cohort.objects.create(
            course=cls.course,
            slug="budget-zoomcamp-2026",
            title="Budget Zoomcamp 2026",
            year=2026,
            visible=True,
            finished=False,
        )
        cls.enrollments = []
        for idx in range(5):
            student = user_model.objects.create_user(
                username=f"lb-student-{idx}@example.invalid",
                email=f"lb-student-{idx}@example.invalid",
            )
            cls.enrollments.append(
                Enrollment.objects.create(
                    student=student,
                    course=cls.cohort,
                    display_name=f"Learner {idx}",
                    total_score=100 - idx * 10,
                    position_on_leaderboard=idx + 1,
                )
            )

    def test_course_detail_warm_query_budget(self) -> None:
        path = f"/courses/{self.course.slug}"
        first = self.client.get(path)
        self.assertEqual(first.status_code, 200)
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        # Current main spends 23 queries on a single-cohort course family page;
        # pin that ceiling here so regressions fail immediately while sibling
        # course-view deduplication (f0d886b1 / A-06) tightens it further.
        self.assertLessEqual(
            len(captured),
            24,
            f"{path} spent {len(captured)} queries warm (budget 24)",
        )

    def test_leaderboard_and_breakdown_warm_query_budgets(self) -> None:
        lb_path = f"/courses/{self.course.slug}/{self.cohort.year}/leaderboard"
        first = self.client.get(lb_path)
        self.assertEqual(first.status_code, 200)
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(lb_path)
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(
            len(captured),
            12,
            f"{lb_path} spent {len(captured)} queries warm (budget 12)",
        )

        breakdown_path = (
            f"/courses/{self.course.slug}/{self.cohort.year}/leaderboard/{self.enrollments[0].pk}/"
        )
        first_bd = self.client.get(breakdown_path)
        self.assertEqual(first_bd.status_code, 200)
        with CaptureQueriesContext(connection) as captured_bd:
            response_bd = self.client.get(breakdown_path)
        self.assertEqual(response_bd.status_code, 200)
        self.assertLessEqual(
            len(captured_bd),
            15,
            f"{breakdown_path} spent {len(captured_bd)} queries warm (budget 15)",
        )
