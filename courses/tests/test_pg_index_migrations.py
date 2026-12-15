"""Tests for concurrent performance index migrations and course/leaderboard query budgets."""

from __future__ import annotations

import importlib
import re
import uuid
from collections import Counter
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

from community_base.events.models import Event
from django.contrib.auth import get_user_model
from django.db import NotSupportedError, connection, migrations, models
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from core.migration_operations import AddIndexConcurrently, RemoveIndexConcurrently
from courses.models import Cohort, Course, Enrollment

_SQL_TABLE_RE = re.compile(r'(?:FROM|JOIN)\s+"?([a-zA-Z0-9_]+)"?', re.IGNORECASE)


def _table_read_counts(captured: CaptureQueriesContext) -> dict[str, int]:
    counts: Counter[str] = Counter()
    for query in captured:
        for table in set(_SQL_TABLE_RE.findall(query["sql"])):
            counts[table] += 1
    return dict(counts)


def _total_sql_ms(captured: CaptureQueriesContext) -> float:
    return sum(float(query["time"]) * 1000.0 for query in captured)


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

    def test_remove_index_uses_concurrently_on_postgresql_and_rejects_atomic_block(self) -> None:
        from django.db.migrations.state import ModelState, ProjectState

        index = models.Index(fields=["course"], name="test_concurrent_drop_idx")
        op = RemoveIndexConcurrently(model_name="enrollment", name="test_concurrent_drop_idx")
        self.assertFalse(op.atomic)

        model_state = ModelState.from_model(Enrollment)
        model_state.options["indexes"] = [index]
        project_state = ProjectState()
        project_state.add_model(model_state)
        state = MagicMock()
        state.apps.get_model.return_value = Enrollment
        state.models = project_state.models

        fake_conn = SimpleNamespace(vendor="postgresql", alias="default", in_atomic_block=True)
        schema_editor = MagicMock(connection=fake_conn)
        with self.assertRaises(NotSupportedError):
            op.database_forwards("courses", schema_editor, state, state)

        fake_conn.in_atomic_block = False
        op.database_forwards("courses", schema_editor, state, state)
        schema_editor.remove_index.assert_called_once_with(Enrollment, index, concurrently=True)

        op.database_backwards("courses", schema_editor, state, state)
        schema_editor.add_index.assert_called_once_with(Enrollment, index, concurrently=True)

    def test_all_new_index_migrations_are_non_atomic_and_concurrent(self) -> None:
        migration_modules = (
            "courses.migrations.0054_concurrent_perf_indexes",
            "courses.migrations.0087_courseregistration_course_email_idx",
            "event_registrants.migrations.0012_eventregistrantidentity_norm_email_idx",
            "content.migrations.0010_synceddocument_source_updated_idx",
            "event_registrants.migrations.0017_eventregistration_index_cleanup",
        )
        for mod_path in migration_modules:
            with self.subTest(migration=mod_path):
                mod = importlib.import_module(mod_path)
                migration_cls = mod.Migration
                self.assertFalse(migration_cls.atomic)
                self.assertTrue(migration_cls.operations)
                for op in migration_cls.operations:
                    self.assertIsInstance(
                        op,
                        (AddIndexConcurrently, RemoveIndexConcurrently, migrations.RenameIndex),
                    )


class PerformanceIndexesPresentTests(TestCase):
    def test_all_five_performance_indexes_exist_in_schema(self) -> None:
        expected = (
            ("courses_courseregistration", "courses_reg_camp_course_dt_idx"),
            # registered_count per cohort (intake 91ac3fc5).
            ("courses_courseregistration", "courses_reg_course_email_idx"),
            ("courses_enrollment", "courses_enr_cert_course_idx"),
            ("event_registrants_eventregistrantidentity", "event_reg_ident_norm_email_idx"),
            ("event_registrants_eventregistration", "evt_reg_attending_evt_id_idx"),
            ("content_synceddocument", "synced_doc_source_updated_idx"),
        )
        with connection.cursor() as cursor:
            for table, index_name in expected:
                with self.subTest(table=table, index=index_name):
                    constraints = connection.introspection.get_constraints(cursor, table)
                    self.assertIn(index_name, constraints)
                    self.assertTrue(constraints[index_name]["index"])

    def test_event_registration_indexes_have_no_duplicate_identity_index(self) -> None:
        with connection.cursor() as cursor:
            constraints = connection.introspection.get_constraints(
                cursor, "event_registrants_eventregistration"
            )
        self.assertNotIn("event_registrants_reg_identity", constraints)
        identity_indexes = [
            name
            for name, info in constraints.items()
            if info["index"] and info["columns"] == ["identity_id"]
        ]
        self.assertEqual(len(identity_indexes), 1, identity_indexes)
        self.assertEqual(constraints["evt_reg_updated_at_idx"]["columns"], ["updated_at"])
        self.assertEqual(
            constraints["evt_reg_evt_prov_status_idx"]["columns"],
            ["event_id", "provider", "status"],
        )


class CourseAndLeaderboardQueryBudgetTests(TestCase):
    course: Course
    cohort: Cohort
    enrollments: list[Enrollment]
    event: Event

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
        cls.event = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=900123,
            title="Budget Verification Webinar",
            slug="budget-verification-webinar",
            status="upcoming",
            start_datetime=timezone.now() + timedelta(days=7),
            kind="standard",
            tags=["dtc-type:webinar"],
        )

    def _assert_no_table_read_more_than_twice(
        self, path: str, captured: CaptureQueriesContext
    ) -> None:
        over_limit = {t: n for t, n in _table_read_counts(captured).items() if n > 2}
        self.assertEqual(
            over_limit,
            {},
            f"{path} read table(s) more than twice warm: {over_limit}",
        )

    def test_home_warm_query_budget(self) -> None:
        path = "/"
        first = self.client.get(path)
        self.assertEqual(first.status_code, 200)
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(
            len(captured),
            15,
            f"{path} spent {len(captured)} queries warm (budget <= 15)",
        )
        self.assertLess(
            _total_sql_ms(captured),
            150.0,
            f"{path} spent {_total_sql_ms(captured):.1f} ms SQL warm (budget < 150 ms)",
        )
        self._assert_no_table_read_more_than_twice(path, captured)

    def test_course_detail_warm_query_budget(self) -> None:
        path = f"/courses/{self.course.slug}"
        first = self.client.get(path)
        self.assertEqual(first.status_code, 200)
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(
            len(captured),
            15,
            f"{path} spent {len(captured)} queries warm (budget <= 15; AC2 target <= 20)",
        )
        self.assertLess(
            _total_sql_ms(captured),
            200.0,
            f"{path} spent {_total_sql_ms(captured):.1f} ms SQL warm (budget < 200 ms)",
        )
        self._assert_no_table_read_more_than_twice(path, captured)

    def test_event_detail_warm_query_budget(self) -> None:
        path = f"/events/{self.event.public_id}/{self.event.slug}"
        first = self.client.get(path)
        self.assertEqual(first.status_code, 200)
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(
            len(captured),
            15,
            f"{path} spent {len(captured)} queries warm (budget <= 15)",
        )
        self._assert_no_table_read_more_than_twice(path, captured)

    def test_leaderboard_and_breakdown_warm_query_budgets(self) -> None:
        lb_path = f"/courses/{self.course.slug}/{self.cohort.year}/leaderboard"
        first = self.client.get(lb_path)
        self.assertEqual(first.status_code, 200)
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(lb_path)
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(
            len(captured),
            10,
            f"{lb_path} spent {len(captured)} queries warm (budget <= 10)",
        )
        self._assert_no_table_read_more_than_twice(lb_path, captured)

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
            12,
            f"{breakdown_path} spent {len(captured_bd)} queries warm (budget <= 12)",
        )
        self._assert_no_table_read_more_than_twice(breakdown_path, captured_bd)

    def test_authenticated_home_and_course_warm_query_budgets(self) -> None:
        student = self.enrollments[0].student
        self.client.force_login(student)
        for path, max_q, max_ms in (
            ("/", 15, 150.0),
            (f"/courses/{self.course.slug}", 15, 200.0),
            (f"/courses/{self.course.slug}/{self.cohort.year}", 20, 200.0),
        ):
            with self.subTest(path=path):
                first = self.client.get(path)
                self.assertEqual(first.status_code, 200)
                with CaptureQueriesContext(connection) as captured:
                    response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertLessEqual(
                    len(captured),
                    max_q,
                    f"auth {path} spent {len(captured)} queries warm (budget <= {max_q})",
                )
                sql_ms = _total_sql_ms(captured)
                self.assertLess(
                    sql_ms,
                    max_ms,
                    f"auth {path} spent {sql_ms:.1f} ms SQL warm (budget < {max_ms} ms)",
                )
